import asyncio
import json
import shlex
import subprocess
import sys
import time

import httpx
import jwt
import pytest
from fastapi import HTTPException
from firecrest import UnexpectedStatusException

import src.backend as backend_module
from src import config, lumi_jobs, lumi_session


def http_error(code):
    request = httpx.Request("GET", "https://api.lumi.example/v1/status")
    return UnexpectedStatusException(
        [httpx.Response(code, json={"message": "error"}, request=request)], 200
    )


def make_token(lifetime=86400):
    return jwt.encode({"exp": int(time.time()) + lifetime}, "secret", algorithm="HS256")


class FakeFirecrest:
    """Stands in for firecrest.v2.AsyncFirecrest. Submitted jobs run bell_runner.py locally with --fake."""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.files = {}  # remote path -> local path
        self.uploads, self.scripts, self.submits, self.removed = [], [], [], []
        self.states = {}
        self.final_state = "COMPLETED"
        self.run_runner = True
        self.auth_fail_on = set()
        self.accounts = ["project_1"]
        self.closed = False

    def _check(self, name):
        if name in self.auth_fail_on:
            raise http_error(401)

    async def userinfo(self, system):
        self._check("userinfo")
        return {
            "user": {"id": "1", "name": "alice"},
            "accounts": [{"id": "2", "name": a} for a in self.accounts],
        }

    async def mkdir(self, system, path, create_parents=False):
        self._check("mkdir")

    async def stat(self, system, path):
        raise http_error(404)

    async def upload(self, system, local_file, directory, filename, **kwargs):
        self.uploads.append(f"{directory}/{filename}")

    async def submit(
        self, system, working_dir, script_str, account=None, partition=None
    ):
        self._check("submit")
        job_id = str(100 + len(self.scripts))
        self.scripts.append(script_str)
        self.submits.append(
            {"working_dir": working_dir, "account": account, "partition": partition}
        )
        self.states[job_id] = ["PENDING", "RUNNING", self.final_state]
        if self.run_runner:
            args = shlex.split(script_str.strip().splitlines()[-1])
            out = args[args.index("--out") + 1]
            local_out = self.tmp_path / f"{job_id}-result.json"
            args[1] = str(lumi_jobs.RUNNER_PATH)
            args[args.index("--out") + 1] = str(local_out)
            subprocess.run([sys.executable, *args[1:], "--fake"], check=False)
            self.files[out] = local_out
        return {"jobId": int(job_id)}

    async def job_info(self, system, jobid):
        self._check("job_info")
        states = self.states[jobid]
        state = states.pop(0) if len(states) > 1 else states[0]
        return [{"jobId": jobid, "status": {"state": state}}]

    async def view(self, system, path):
        if path not in self.files:
            raise http_error(400)
        return self.files[path].read_text()

    async def tail(self, system, path, num_lines=None):
        return {"output": {"content": "Traceback: something broke"}}

    async def rm(self, system, path):
        self.removed.append(path)

    async def cancel_job(self, system, job_id):
        pass

    async def close_session(self):
        self.closed = True


@pytest.fixture
def lumi(monkeypatch, tmp_path):
    fake = FakeFirecrest(tmp_path)
    monkeypatch.setattr(lumi_session, "AsyncFirecrest", lambda **kwargs: fake)
    monkeypatch.setattr(config, "LAYOUT_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "LUMI_JOB_POLL_SECONDS", 0)
    manager = lumi_session.LumiSessionManager()
    monkeypatch.setattr(lumi_session, "manager", manager)
    monkeypatch.setattr("src.routes.submit.lumi_manager", manager)
    backend_module.init_backend()
    yield manager, fake
    backend_module.clear_hpc()


def connect(manager, account="project_1", token=None):
    return asyncio.run(manager.connect(token or make_token(), account))


def test_connect_checks_token_and_uploads_runner(lumi):
    manager, fake = lumi
    status = connect(manager)

    assert status["state"] == "ready"
    assert status["username"] == "alice"
    assert status["workdir"] == "/scratch/project_1/alice/entanglement-game"
    assert fake.uploads == [
        f"/scratch/project_1/alice/entanglement-game/{lumi_jobs.runner_filename()}"
    ]
    assert status["token_expires_at"] > time.time()


@pytest.mark.parametrize(
    "token, account, message",
    [
        ("not-a-jwt", "project_1", "doesn't look like"),
        (None, "project 1; rm -rf", "Invalid Slurm project"),
    ],
)
def test_connect_rejects_bad_input(lumi, token, account, message):
    manager, _ = lumi
    with pytest.raises(ValueError, match=message):
        asyncio.run(manager.connect(token or make_token(), account))
    assert manager.state == "idle"


def test_connect_rejects_expired_token(lumi):
    manager, _ = lumi
    with pytest.raises(ValueError, match="expired"):
        connect(manager, token=make_token(lifetime=60))


def test_connect_fails_for_rejected_token_or_wrong_project(lumi):
    manager, fake = lumi
    fake.auth_fail_on = {"userinfo"}
    assert connect(manager)["error"] == "FireCREST rejected the token"
    assert manager.state == "failed"

    fake.auth_fail_on = set()
    assert "not a member of project_2" in connect(manager, account="project_2")["error"]


def test_select_device_fetches_layout_then_switches(lumi):
    manager, fake = lumi
    connect(manager)

    async def run():
        res = await manager.select_device("q50")
        assert res == {"device": "simulator", "status": "loading"}
        await asyncio.gather(*manager._tasks)

    asyncio.run(run())

    assert config.DEVICE == "q50"
    assert manager.devices["q50"]["layout"] == "ready"
    assert backend_module.max_user_qubit() == 54
    assert "export DEVICES=(q50)" in fake.scripts[0]
    assert " architecture --device q50 " in fake.scripts[0]

    # Cached now: switching again needs no job
    backend_module.set_device("simulator")
    assert asyncio.run(manager.select_device("q50")) == {"device": "q50"}
    assert len(fake.scripts) == 1


def test_run_bell_batch_runs_pairs_in_a_slurm_job(lumi):
    manager, fake = lumi
    connect(manager)

    counts = asyncio.run(manager.run_bell_batch("q20", [[1, 2], [3, 4], [1, 99]], 100))

    assert [sum(c.values()) for c in counts] == [100, 100, 0]
    script = fake.scripts[0]
    assert "#SBATCH --partition=q_fiqci" in script
    assert "#SBATCH --account=project_1" in script
    assert "export DEVICES=(radiance20)" in script
    assert "--pairs '[[1, 2], [3, 4], [1, 99]]'" in script
    assert fake.submits[0]["partition"] == "q_fiqci"
    assert fake.submits[0]["account"] == "project_1"
    # The successful job's directory is cleaned up
    assert fake.removed == [fake.submits[0]["working_dir"]]
    assert manager.active_jobs == {}


def test_failed_job_reports_stderr_and_keeps_its_dir(lumi):
    manager, fake = lumi
    connect(manager)
    fake.run_runner = False
    fake.final_state = "FAILED"

    with pytest.raises(
        lumi_jobs.LumiJobError, match="FAILED without a result.*something broke"
    ):
        asyncio.run(manager.run_bell_batch("q50", [[1, 2]], 100))
    assert fake.removed == []


def test_rejected_token_during_job_expires_session(lumi):
    manager, fake = lumi
    connect(manager)
    backend_module.register_hpc(
        "q50",
        backend_module.HPCDevice(
            "q50",
            {
                "qubits": ["QB1", "QB2"],
                "coupling": [["QB1", "QB2"]],
                "basis_gates": ["r", "cz", "measure"],
            },
        ),
    )
    backend_module.use_hpc("q50")
    fake.auth_fail_on = {"job_info"}

    with pytest.raises(lumi_session.LumiSessionExpired):
        asyncio.run(manager.run_bell_batch("q50", [[1, 2]], 100))

    assert manager.state == "expired"
    assert config.DEVICE == "q50"
    from src.routes.submit import submit

    with pytest.raises(HTTPException) as exc:
        asyncio.run(submit({"username": "u", "q1": 1, "q2": 2}))
    assert exc.value.status_code == 503


def test_token_expiry_ends_session(lumi, monkeypatch):
    manager, _ = lumi
    connect(manager, token=make_token(lifetime=3600))
    assert manager.is_ready
    monkeypatch.setattr(lumi_session, "TOKEN_EXPIRY_MARGIN_SECONDS", 7200)
    assert not manager.is_ready
    assert manager.state == "expired"


def test_logout_returns_to_simulator(lumi):
    manager, fake = lumi
    connect(manager)
    asyncio.run(manager.run_bell_batch("q50", [[1, 2]], 10))
    manager._set_layout(
        "q50",
        json.loads(
            json.dumps(
                {
                    "qubits": ["QB1", "QB2"],
                    "coupling": [["QB1", "QB2"]],
                    "basis_gates": ["r", "cz", "measure"],
                }
            )
        ),
    )
    backend_module.use_hpc("q50")

    asyncio.run(manager.logout())

    assert manager.state == "idle"
    assert fake.closed
    assert config.DEVICE == "simulator"
    assert not backend_module.has_hpc("q50")


def test_render_script_rejects_injection():
    base = dict(
        job_dir="/scratch/p/u/jobs/1",
        runner="/scratch/p/u/bell_runner.py",
        device="q50",
        args=["run"],
        account="project_1",
        partition="q_fiqci",
        time_limit="00:15:00",
        job_name="entanglement-game-run",
    )
    assert lumi_jobs.render_script(**base)
    for key, value in [
        ("account", "project_1\n#SBATCH --nodes=100"),
        ("job_dir", "/scratch/p/$(reboot)"),
        ("job_dir", "/scratch/../etc"),
        ("time_limit", "99:00:00; reboot"),
    ]:
        with pytest.raises(ValueError):
            lumi_jobs.render_script(**{**base, key: value})


@pytest.mark.parametrize(
    "jobs, expected",
    [
        ([], "PENDING"),
        ([{"status": {"state": "RUNNING"}}], "RUNNING"),
        ([{"status": {"state": "CANCELLED by 123"}}], "CANCELLED"),
        ([{"state": {"current": ["COMPLETED"]}}], "COMPLETED"),
    ],
)
def test_parse_state(jobs, expected):
    assert lumi_jobs.parse_state(jobs) == expected

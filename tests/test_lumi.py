import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
import time

import httpx
import jwt
import pytest
from fastapi import HTTPException
from firecrest import UnexpectedStatusException

import src.backend as backend_module
from src import config, lumi_jobs, lumi_session, lumi_worker


def http_error(code):
    request = httpx.Request("GET", "https://api.lumi.example/v1/status")
    return UnexpectedStatusException(
        [httpx.Response(code, json={"message": "error"}, request=request)], 200
    )


def make_token(lifetime=86400):
    return jwt.encode(
        {"exp": int(time.time()) + lifetime}, "test-signing-key" * 2, algorithm="HS256"
    )


class FakeFirecrest:
    """Stands in for firecrest.v2.AsyncFirecrest.

    Remote paths are mirrored under tmp_path/remote. Submitted jobs run bell_runner.py locally
    with --fake; `serve` jobs run in the background until they stop or are cancelled.
    """

    def __init__(self, tmp_path):
        self.root = tmp_path / "remote"
        self.uploads, self.scripts, self.submits, self.removed = [], [], [], []
        self.cancelled = []
        self.states = {}
        self.procs = {}  # job id -> Popen of a serve job
        self.final_state = "COMPLETED"
        self.run_runner = True
        self.serve_command = (
            None  # replaces a serve job's command, e.g. to make it fail
        )
        self.auth_fail_on = set()
        self.accounts = ["project_1"]
        self.closed = False

    def local(self, path):
        return self.root / path.lstrip("/")

    def kill_all(self):
        for proc in self.procs.values():
            proc.kill()
            proc.wait()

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
        self.local(path).mkdir(parents=True, exist_ok=True)

    async def stat(self, system, path):
        raise http_error(404)

    async def upload(self, system, local_file, directory, filename, **kwargs):
        self._check("upload")
        self.uploads.append(f"{directory}/{filename}")
        target = self.local(directory) / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local_file, target)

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
        args = shlex.split(script_str.strip().splitlines()[-1])
        args = [str(self.local(a)) if a.startswith("/") else a for a in args]
        args[1] = str(lumi_jobs.RUNNER_PATH)
        command = [sys.executable, *args[1:], "--fake"]
        if args[2] == "serve":
            job_dir = self.local(working_dir)
            self.procs[job_id] = subprocess.Popen(
                self.serve_command or command,
                env={**os.environ, "SLURM_JOB_ID": job_id},
                stdout=open(job_dir / "stdout.log", "w"),
                stderr=open(job_dir / "stderr.log", "w"),
            )
        elif self.run_runner:
            subprocess.run(command, check=False)
        return {"jobId": int(job_id)}

    async def job_info(self, system, jobid):
        self._check("job_info")
        if jobid in self.cancelled:
            state = "CANCELLED"
        elif jobid in self.procs:
            code = self.procs[jobid].poll()
            state = (
                "RUNNING" if code is None else "COMPLETED" if code == 0 else "FAILED"
            )
        else:
            states = self.states[jobid]
            state = states.pop(0) if len(states) > 1 else states[0]
        return [{"jobId": jobid, "status": {"state": state}}]

    async def list_files(self, system, path):
        if not self.local(path).is_dir():
            raise http_error(400)
        return [
            {"name": p.name}
            for p in self.local(path).iterdir()
            if not p.name.startswith(".")
        ]

    async def view(self, system, path):
        if not self.local(path).is_file():
            raise http_error(400)
        return self.local(path).read_text()

    async def tail(self, system, path, num_lines=None):
        if self.local(path).is_file():
            return {"output": {"content": self.local(path).read_text()}}
        return {"output": {"content": "Traceback: something broke"}}

    async def rm(self, system, path):
        target = self.local(path)
        if target.is_dir():
            shutil.rmtree(target)
        elif target.exists():
            target.unlink()
        else:
            raise http_error(400)
        self.removed.append(path)

    async def cancel_job(self, system, job_id):
        self.cancelled.append(job_id)
        if job_id in self.procs:
            self.procs[job_id].kill()

    async def close_session(self):
        self.closed = True


@pytest.fixture
def lumi(monkeypatch, tmp_path):
    fake = FakeFirecrest(tmp_path)
    monkeypatch.setattr(lumi_session, "AsyncFirecrest", lambda **kwargs: fake)
    monkeypatch.setattr(config, "LAYOUT_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "LUMI_JOB_POLL_SECONDS", 0)
    monkeypatch.setattr(config, "LUMI_WORKER_POLL_SECONDS", 0.1)
    manager = lumi_session.LumiSessionManager()
    monkeypatch.setattr(lumi_session, "manager", manager)
    monkeypatch.setattr("src.routes.submit.lumi_manager", manager)
    backend_module.init_backend()
    yield manager, fake
    fake.kill_all()
    backend_module.clear_hpc()


@pytest.fixture
def per_batch_jobs(monkeypatch):
    monkeypatch.setattr(config, "LUMI_WORKER", False)


def connect(manager, account="project_1", token=None, partition=None):
    return asyncio.run(manager.connect(token or make_token(), account, partition))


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
    layout_jobs = [s for s in fake.scripts if " architecture --device q50 " in s]
    assert len(layout_jobs) == 1
    assert "export DEVICES=(q50)" in layout_jobs[0]
    # The worker was started alongside
    assert any(" serve --device q50 " in s for s in fake.scripts)

    # Cached now: switching again needs no layout job
    backend_module.set_device("simulator")
    assert asyncio.run(manager.select_device("q50")) == {"device": "q50"}
    assert sum(" architecture " in s for s in fake.scripts) == 1


def test_worker_runs_batches(lumi):
    manager, fake = lumi
    connect(manager)

    async def run():
        return await asyncio.gather(
            manager.run_bell_batch("q20", [[1, 2], [3, 4], [1, 99]], 100),
            manager.run_bell_batch("q20", [[5, 6]], 100),
        )

    first, second = asyncio.run(run())

    assert [sum(c.values()) for c in first] == [100, 100, 0]
    assert [sum(c.values()) for c in second] == [100]
    # One worker job ran both batches; no job per batch
    assert len(fake.scripts) == 1
    script = fake.scripts[0]
    assert "#SBATCH --time=02:00:00" in script
    assert "export DEVICES=(radiance20)" in script
    assert (
        " serve --device q20 --dir /scratch/project_1/alice/entanglement-game/workers/q20-"
        in script
    )
    worker = manager._workers["q20"]
    assert list(fake.local(f"{worker.dir}/outbox").iterdir()) == []
    assert manager.status()["workers"]["q20"]["jobs"][0]["state"] == "RUNNING"
    # The worker tracks the IQM job's status
    iqm = json.loads(fake.local(f"{worker.dir}/status/100.json").read_text())
    assert iqm["status"] == "DONE"
    assert iqm["iqm_job_id"]
    log = next(fake.local(f"{worker.dir}/jobs").glob("*/stdout.log")).read_text()
    assert f"IQM job {iqm['iqm_job_id']} (" in log

    # Another batch reuses the running worker
    counts = asyncio.run(manager.run_bell_batch("q20", [[7, 8]], 50))
    assert sum(counts[0].values()) == 50
    assert len(fake.scripts) == 1

    # Logging out cancels the worker and removes its directory
    asyncio.run(manager.logout())
    assert fake.cancelled == ["100"]
    assert not fake.local(worker.dir).exists()


def test_chosen_partition_is_used_for_jobs(lumi, per_batch_jobs):
    manager, fake = lumi
    assert connect(manager)["partition"] == "q_fiqci"
    status = connect(manager, partition="small")
    assert status["partition"] == "small"
    assert status["partitions"] == ["q_fiqci", "small"]

    asyncio.run(manager.run_bell_batch("q20", [[1, 2]], 100))

    assert "#SBATCH --partition=small" in fake.scripts[0]
    assert fake.submits[0]["partition"] == "small"


def test_unknown_partition_is_rejected(lumi):
    manager, _ = lumi
    with pytest.raises(ValueError, match="Invalid Slurm partition"):
        connect(manager, partition="standard-g")
    assert manager.state == "idle"


def test_reconnecting_with_another_partition_replaces_the_worker(lumi):
    manager, fake = lumi
    connect(manager)
    asyncio.run(manager.run_bell_batch("q20", [[1, 2]], 100))
    old = manager._workers["q20"]
    assert "#SBATCH --partition=q_fiqci" in fake.scripts[0]

    connect(manager, partition="small")
    assert "q20" not in manager._workers
    assert fake.cancelled == ["100"]
    assert not fake.local(old.dir).exists()

    asyncio.run(manager.run_bell_batch("q20", [[1, 2]], 100))
    assert manager._workers["q20"].partition == "small"
    assert "#SBATCH --partition=small" in fake.scripts[-1]
    asyncio.run(manager.logout())


def test_worker_reports_batches_running_once_iqm_runs_them(lumi):
    _, fake = lumi
    worker = lumi_worker.DeviceWorker(
        get_client=lambda: fake,
        device="q50",
        directory="/scratch/p/u/workers/q50-1",
        runner="/scratch/p/u/bell_runner.py",
        account="project_1",
        partition="q_fiqci",
        is_active=lambda: True,
        on_auth_error=lambda: None,
    )
    job = {"state": "RUNNING", "job_dir": "", "running_since": time.time()}
    running = []

    async def on_running(batch):
        running.append(batch)

    status = fake.local(f"{worker.dir}/status/100.json")
    status.parent.mkdir(parents=True)

    def write_status(**fields):
        status.write_text(
            json.dumps(
                {"iqm_job_id": "j1", "batches": ["a", "b"], "updated_at": 0, **fields}
            )
        )

    async def run():
        worker._on_running = {
            "a": lambda: on_running("a"),
            "b": lambda: on_running("b"),
        }
        write_status(status="QUEUED", running_at=None)
        await worker._read_iqm_status("100", job)
        assert running == []
        # Seen RUNNING by the worker, though DONE by the time the backend reads it
        write_status(status="DONE", running_at=1.0)
        await worker._read_iqm_status("100", job)
        await worker._read_iqm_status("100", job)

    asyncio.run(run())
    assert running == ["a", "b"]


def test_failed_worker_fails_its_batches_with_stderr(lumi):
    manager, fake = lumi
    connect(manager)
    fake.serve_command = [sys.executable, "-c", "import sys; sys.exit('IQM is down')"]

    with pytest.raises(lumi_jobs.LumiJobError, match="ended FAILED.*IQM is down"):
        asyncio.run(manager.run_bell_batch("q50", [[1, 2]], 100))
    worker = manager._workers["q50"]
    assert "IQM is down" in manager.status()["workers"]["q50"]["error"]
    # Its batch won't run later
    assert list(fake.local(f"{worker.dir}/inbox").iterdir()) == []

    # The next batch starts a new worker
    fake.serve_command = None
    counts = asyncio.run(manager.run_bell_batch("q50", [[1, 2]], 100))
    assert sum(counts[0].values()) == 100
    assert len(fake.scripts) == 2
    assert manager.status()["workers"]["q50"]["error"] is None


def test_worker_is_renewed_before_it_stops(lumi, monkeypatch):
    manager, fake = lumi
    connect(manager)
    # Each worker serves 15 s; its successor is submitted 13 s before that
    monkeypatch.setattr(config, "LUMI_WORKER_TIME", "00:00:20")
    monkeypatch.setattr(config, "LUMI_WORKER_STOP_MARGIN_SECONDS", 5)
    monkeypatch.setattr(config, "LUMI_WORKER_RENEW_SECONDS", 13)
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

    async def run():
        results = []
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            results += await manager.run_bell_batch("q50", [[1, 2]], 10)
            await asyncio.sleep(1)
        return results

    results = asyncio.run(run())

    assert len(fake.scripts) >= 2
    assert "100" in fake.procs and fake.procs["100"].poll() == 0  # stopped on its own
    assert all(sum(c.values()) == 10 for c in results)


def test_run_bell_batch_runs_pairs_in_a_slurm_job(lumi, per_batch_jobs):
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


def test_failed_job_reports_stderr_and_keeps_its_dir(lumi, per_batch_jobs):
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
        asyncio.run(submit({"username": "u", "q1": 1, "q2": 2}, None))
    assert exc.value.status_code == 503


def test_token_expiry_ends_session(lumi, monkeypatch):
    manager, _ = lumi
    connect(manager, token=make_token(lifetime=3600))
    assert manager.is_ready
    monkeypatch.setattr(lumi_session, "TOKEN_EXPIRY_MARGIN_SECONDS", 7200)
    assert not manager.is_ready
    assert manager.state == "expired"


def test_logout_returns_to_simulator(lumi, per_batch_jobs):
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

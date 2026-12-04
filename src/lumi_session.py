"""LUMI (FireCREST) session handling for the Q50 and Q20 quantum computers.

The admin pastes a FireCREST access token (MyCSC, valid 24 h) and a Slurm project in
the admin panel. The token is only kept in memory. On connect the backend checks the
token, creates the work dir on LUMI and uploads remote/bell_runner.py there.

Selecting a device loads its qubit layout, from a local cache or by running the
runner's `architecture` command in a Slurm job, and starts the device's worker job.
Game circuits are run by the worker (see src/lumi_worker.py), or with LUMI_WORKER=0 as
one Slurm job per batch (see src/lumi_jobs.py). Either way only qubit numbers are sent.
"""

import asyncio
import json
import logging
import time
import uuid
from pathlib import Path

import jwt
from firecrest import FirecrestException
from firecrest.v2 import AsyncFirecrest

import src.backend as backend_module
from src import config, lumi_jobs
from src.lumi_worker import DeviceWorker

logger = logging.getLogger(__name__)

# Treat the token as expired this long before it does, so jobs in flight can still finish
TOKEN_EXPIRY_MARGIN_SECONDS = 300


class LumiSessionExpired(Exception):
    pass


class _TokenAuth:
    """pyfirecrest authorization object for a pasted access token."""

    def __init__(self, token: str):
        self._token = token

    def get_access_token(self) -> str:
        return self._token


def _jwt_claims(token: str | None) -> dict:
    if not token:
        return {}
    try:
        return jwt.decode(token, options={"verify_signature": False})
    except Exception:
        return {}


def _cache_path(device: str) -> Path:
    return Path(config.LAYOUT_CACHE_DIR) / f"layout-{device}.json"


def _describe(exc: Exception) -> str:
    if lumi_jobs.is_auth_error(exc):
        return "FireCREST rejected the token"
    if isinstance(exc, FirecrestException):
        code = lumi_jobs.status_code(exc)
        return (
            f"FireCREST request failed (HTTP {code})"
            if code
            else "FireCREST request failed"
        )
    return str(exc) or type(exc).__name__


class LumiSessionManager:
    def __init__(self):
        self._client = None
        self._token = None
        self._generation = 0
        self._tasks = set()
        self._layouts = {}  # device -> layout dict
        self._pending_device = None  # device to switch to once its layout is loaded
        self._workers = {}  # device -> DeviceWorker

        self.state = "idle"  # idle | connecting | ready | failed | expired
        self.account = config.SLURM_ACCOUNT
        self.partition = config.SLURM_PARTITION
        self.username = None
        self.workdir = None
        self.runner = None
        self.error = None
        self.connected_at = None
        self.devices = {
            d: {"layout": "none", "fetched_at": None, "error": None}
            for d in backend_module.HPC_DEVICES
        }
        self.active_jobs = {}  # job id -> {"device", "kind", "circuits", "state", "submitted_at"}

    # Session

    @property
    def is_ready(self) -> bool:
        self._expire_if_needed()
        return self.state == "ready"

    def _token_expires_at(self) -> float | None:
        exp = _jwt_claims(self._token).get("exp")
        return exp - TOKEN_EXPIRY_MARGIN_SECONDS if exp else None

    def _expire_if_needed(self) -> None:
        expires_at = self._token_expires_at()
        if (
            self.state == "ready"
            and expires_at is not None
            and time.time() >= expires_at
        ):
            self._mark_expired("FireCREST token expired, paste a new one")

    def _mark_expired(self, message: str) -> None:
        self.state = "expired"
        self.error = message
        logger.warning(message)

    def check_session(self) -> None:
        if not self.is_ready:
            raise LumiSessionExpired("No active LUMI session")

    async def connect(
        self, token: str, account: str, partition: str | None = None
    ) -> dict:
        token = (token or "").strip()
        account = (account or "").strip()
        partition = (partition or config.SLURM_PARTITION).strip()
        if self.state == "connecting":
            raise RuntimeError("A LUMI connection is already in progress")
        if not lumi_jobs.valid_account(account):
            raise ValueError("Invalid Slurm project")
        if partition not in config.SLURM_PARTITIONS:
            raise ValueError(
                f"Invalid Slurm partition, choose one of {', '.join(config.SLURM_PARTITIONS)}"
            )
        exp = _jwt_claims(token).get("exp")
        if not exp:
            raise ValueError("That doesn't look like a FireCREST access token")
        if exp - TOKEN_EXPIRY_MARGIN_SECONDS <= time.time():
            raise ValueError("The token has expired, get a new one from MyCSC")

        self._generation += 1
        gen = self._generation
        self.state = "connecting"
        self.error = None

        client = AsyncFirecrest(
            firecrest_url=config.FIRECREST_URL, authorization=_TokenAuth(token)
        )
        if config.FIRECREST_API_VERSION:
            client.set_api_version(config.FIRECREST_API_VERSION)
        system = config.FIRECREST_SYSTEM
        try:
            info = await client.userinfo(system)
            username = info["user"]["name"]
            accounts = [a.get("name") for a in info.get("accounts") or []]
            if accounts and account not in accounts:
                raise ValueError(f"{username} is not a member of {account}")

            workdir = config.FIRECREST_WORKDIR.format(
                account=account, user=username
            ).rstrip("/")
            if not lumi_jobs.valid_path(workdir):
                raise ValueError(f"Invalid work dir {workdir}")
            await client.mkdir(system, workdir, create_parents=True)

            runner = f"{workdir}/{lumi_jobs.runner_filename()}"
            try:
                await client.stat(system, runner)
            except FirecrestException as exc:
                if lumi_jobs.is_auth_error(exc):
                    raise
                await client.upload(
                    system,
                    local_file=str(lumi_jobs.RUNNER_PATH),
                    directory=workdir,
                    filename=Path(runner).name,
                )
                logger.info(f"Uploaded runner to {runner}")
        except Exception as exc:
            logger.exception(f"LUMI connect failed: {exc}")
            await client.close_session()
            if gen == self._generation:
                self.state = "failed"
                self.error = _describe(exc)
            return self.status()

        if gen != self._generation:
            await client.close_session()
            return self.status()

        old_client = self._client
        self._client = client
        self._token = token
        self.account = account
        self.partition = partition
        self.username = username
        self.workdir = workdir
        self.runner = runner
        self.state = "ready"
        self.connected_at = time.time()
        logger.info(
            f"Connected to LUMI as {username} ({account}, {partition}), work dir {workdir}"
        )
        if old_client is not None:
            await old_client.close_session()
        # Workers keep running on LUMI while the token is renewed; pick them up again
        for device, worker in list(self._workers.items()):
            same_session = (
                worker.dir.startswith(f"{workdir}/") and worker.account == account
            )
            if same_session and worker.partition == partition:
                worker.start()
            elif same_session:
                logger.info(f"Stopping the {device} worker in {worker.partition}")
                del self._workers[device]
                await worker.stop()
            else:
                logger.warning(f"Leaving the {device} worker of the previous session")
                del self._workers[device]
        return self.status()

    async def logout(self) -> None:
        await self.stop_workers()
        self._generation += 1
        client = self._client
        self._client = None
        self._token = None
        self._pending_device = None
        self.state = "idle"
        self.username = None
        self.workdir = None
        self.runner = None
        self.error = None
        self.connected_at = None
        self.active_jobs.clear()
        for info in self.devices.values():
            if info["layout"] == "loading":
                info["layout"] = "none"
        backend_module.clear_hpc()
        if client is not None:
            await client.close_session()

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close_session()

    # Jobs

    async def _run_job(
        self, device: str, command: str, extra_args: list[str], circuits: int
    ) -> dict:
        self.check_session()
        client, gen = self._client, self._generation
        job_ids = []

        def on_update(job_id, state):
            if gen != self._generation:
                return
            if job_id not in job_ids:
                job_ids.append(job_id)
            job = self.active_jobs.setdefault(
                job_id,
                {
                    "device": device,
                    "kind": command,
                    "circuits": circuits,
                    "submitted_at": time.time(),
                },
            )
            job["state"] = state

        try:
            return await lumi_jobs.run_runner_job(
                client,
                system=config.FIRECREST_SYSTEM,
                workdir=self.workdir,
                runner=self.runner,
                device=device,
                command=command,
                extra_args=extra_args,
                account=self.account,
                partition=self.partition,
                time_limit=config.SLURM_TIME,
                poll_seconds=config.LUMI_JOB_POLL_SECONDS,
                timeout_seconds=config.LUMI_JOB_TIMEOUT_SECONDS,
                keep_dirs=config.LUMI_KEEP_JOB_DIRS,
                on_update=on_update,
            )
        except FirecrestException as exc:
            if lumi_jobs.is_auth_error(exc) and gen == self._generation:
                self._mark_expired("FireCREST rejected the token, paste a new one")
                raise LumiSessionExpired(str(exc)) from exc
            raise
        finally:
            for job_id in job_ids:
                self.active_jobs.pop(job_id, None)

    def _worker(self, device: str) -> DeviceWorker:
        """The device's worker, started if it isn't running."""
        worker = self._workers.get(device)
        if worker is None:
            worker = self._workers[device] = DeviceWorker(
                get_client=lambda: self._client,
                device=device,
                directory=f"{self.workdir}/workers/{device}-{uuid.uuid4().hex[:8]}",
                runner=self.runner,
                account=self.account,
                partition=self.partition,
                is_active=lambda: device in (config.DEVICE, self._pending_device),
                on_auth_error=lambda: self._mark_expired(
                    "FireCREST rejected the token, paste a new one"
                ),
            )
        worker.start()
        return worker

    async def stop_workers(self) -> None:
        workers = list(self._workers.values())
        self._workers.clear()
        for worker in workers:
            await worker.stop()

    async def run_bell_batch(
        self, device: str, pairs: list[list[int]], shots: int, on_running=None
    ) -> list[dict]:
        """Run Bell circuits on the given user-facing qubit pairs; returns counts in order.

        `await on_running()` is called once the IQM job reports RUNNING. Only the worker can
        tell, so it isn't called with LUMI_WORKER=0.
        """
        if config.LUMI_WORKER:
            self.check_session()
            gen = self._generation
            try:
                result = await self._worker(device).run(pairs, shots, on_running)
            except FirecrestException as exc:
                if lumi_jobs.is_auth_error(exc) and gen == self._generation:
                    self._mark_expired("FireCREST rejected the token, paste a new one")
                    raise LumiSessionExpired(str(exc)) from exc
                raise
        else:
            result = await self._run_job(
                device,
                "run",
                ["--pairs", json.dumps(pairs), "--shots", str(shots)],
                circuits=len(pairs),
            )
        for slot, error in (result.get("pair_errors") or {}).items():
            logger.warning(f"LUMI pair {slot} failed: {error}")
        return result["counts"]

    # Device layouts

    def _load_cached_layout(self, device: str) -> dict | None:
        layout = self._layouts.get(device)
        if layout is None:
            try:
                layout = json.loads(_cache_path(device).read_text())
            except (OSError, ValueError):
                return None
        if not backend_module.has_hpc(device):
            # e.g. after a logout cleared the registered devices
            self._set_layout(device, layout)
        return layout

    def _set_layout(self, device: str, layout: dict) -> None:
        backend_module.register_hpc(device, backend_module.HPCDevice(device, layout))
        self._layouts[device] = layout
        self.devices[device] = {
            "layout": "ready",
            "fetched_at": layout.get("fetched_at"),
            "error": None,
        }

    async def select_device(self, device: str) -> dict:
        """Switch to a LUMI device, loading its layout first if needed."""
        self.check_session()
        if config.LUMI_WORKER:
            # Get the worker through the queue while the layout loads
            self._worker(device)
        if self._load_cached_layout(device) is not None:
            self._pending_device = None
            backend_module.use_hpc(device)
            return {"device": device}
        self._pending_device = device
        self.refresh_layout(device)
        return {"device": config.DEVICE, "status": "loading"}

    def refresh_layout(self, device: str) -> None:
        """Fetch the device's current layout from LUMI in the background."""
        self.check_session()
        if self.devices[device]["layout"] == "loading":
            return
        task = asyncio.create_task(self._fetch_layout(device, self._generation))
        self.devices[device] = {
            **self.devices[device],
            "layout": "loading",
            "error": None,
        }
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _fetch_layout(self, device: str, gen: int) -> None:
        try:
            layout = await self._run_job(device, "architecture", [], circuits=0)
            if gen != self._generation:
                return
            path = _cache_path(device)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(layout))
            self._set_layout(device, layout)
            logger.info(f"Loaded {device} layout ({len(layout['qubits'])} qubits)")
            if self._pending_device == device:
                self._pending_device = None
                backend_module.use_hpc(device)
        except Exception as exc:
            logger.exception(f"Loading {device} layout failed: {exc}")
            if gen == self._generation:
                had_layout = device in self._layouts
                self.devices[device] = {
                    **self.devices[device],
                    "layout": "ready" if had_layout else "failed",
                    "error": _describe(exc),
                }
                if self._pending_device == device:
                    self._pending_device = None

    def status(self) -> dict:
        self._expire_if_needed()
        return {
            "state": self.state,
            "device": config.DEVICE,
            "account": self.account,
            "partition": self.partition,
            "partitions": list(config.SLURM_PARTITIONS),
            "username": self.username,
            "workdir": self.workdir,
            "error": self.error,
            "connected_at": self.connected_at,
            "token_expires_at": self._token_expires_at(),
            "devices": self.devices,
            "active_jobs": [
                {"job_id": job_id, **job} for job_id, job in self.active_jobs.items()
            ],
            "workers": {
                device: worker.status() for device, worker in self._workers.items()
            },
        }


manager = LumiSessionManager()

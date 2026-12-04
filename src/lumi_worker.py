"""Long-lived bell_runner.py `serve` jobs ("workers") that run the game circuits on LUMI.

Starting Python, Qiskit and the IQM backend in a new Slurm job for every batch is slow, so
each device gets a worker job that does it once and then runs batches until shortly before
its time limit. The backend talks to it through files in the worker directory on LUMI:

    inbox/<batch>.json    {"pairs": [[1, 2]], "shots": 1000}, uploaded through FireCREST
    claimed/<job id>/     batches the worker with that Slurm job id is running
    outbox/<batch>.json   results, read back and removed by the backend
    status/<job id>.json  status of the IQM job that worker is waiting for, read while batches are
                          pending; its batches are reported running once it has been seen RUNNING

While the device is in use, the next worker is submitted LUMI_WORKER_RENEW_SECONDS before the
current one stops, so its queue time overlaps the old worker's last minutes. Both can serve
the same inbox because a worker claims a batch with an atomic rename.
"""

import asyncio
import contextlib
import json
import logging
import tempfile
import time
import uuid
from pathlib import Path

from firecrest import FirecrestException

from src import config, lumi_jobs
from src.lumi_jobs import FAILED_STATES, OK_STATES, LumiJobError

logger = logging.getLogger(__name__)


class DeviceWorker:
    def __init__(
        self,
        *,
        get_client,
        device: str,
        directory: str,
        runner: str,
        account: str,
        partition: str,
        is_active,
        on_auth_error,
    ):
        self._get_client = get_client
        self.device = device
        self.dir = directory
        self.runner = runner
        self.account = account
        self.partition = partition
        self._is_active = is_active  # () -> bool: whether the game uses this device
        self._on_auth_error = on_auth_error
        self.serve_seconds = (
            lumi_jobs.seconds(config.LUMI_WORKER_TIME)
            - config.LUMI_WORKER_STOP_MARGIN_SECONDS
        )
        self.jobs = {}  # Slurm job id -> {"state", "job_dir", "running_since"}
        self.error = None
        self._pending = {}  # batch id -> (future, time.monotonic() deadline)
        self._on_running = {}  # batch id -> async callback for when its IQM job runs
        # Set when a worker job failed, so no new one is submitted until the next batch
        self._halted = False
        self._dirs_made = False
        self._task = None

    @property
    def _client(self):
        return self._get_client()

    def start(self) -> None:
        """Start supervising the worker jobs (submitting one if needed), unless already running."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._supervise())

    async def run(self, pairs: list[list[int]], shots: int, on_running=None) -> dict:
        """Run one batch on the worker and return the runner's result.

        `await on_running()` is called once its IQM job has been seen RUNNING.
        """
        self._halted = False
        self.start()
        await self._make_dirs()
        batch_id = uuid.uuid4().hex
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / f"{batch_id}.json"
            path.write_text(json.dumps({"pairs": pairs, "shots": shots}))
            await self._client.upload(
                config.FIRECREST_SYSTEM,
                local_file=str(path),
                directory=f"{self.dir}/inbox",
                filename=path.name,
            )
        future = asyncio.get_running_loop().create_future()
        self._pending[batch_id] = (
            future,
            time.monotonic() + config.LUMI_JOB_TIMEOUT_SECONDS,
        )
        if on_running is not None:
            self._on_running[batch_id] = on_running
        try:
            return await future
        finally:
            self._pending.pop(batch_id, None)
            self._on_running.pop(batch_id, None)

    async def stop(self) -> None:
        """Cancel the worker jobs and remove the worker directory."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        for future, _ in self._pending.values():
            if not future.done():
                future.set_exception(
                    LumiJobError(f"The {self.device} worker was stopped")
                )
        system = config.FIRECREST_SYSTEM
        for job_id in list(self.jobs):
            try:
                await self._client.cancel_job(system, job_id)
            except Exception as exc:
                logger.warning(f"Could not cancel LUMI worker job {job_id}: {exc}")
        self.jobs.clear()
        # Kept after a failure, like the directories of failed jobs
        if not config.LUMI_KEEP_JOB_DIRS and self.error is None:
            try:
                await self._client.rm(system, self.dir)
            except Exception as exc:
                logger.info(f"Could not remove LUMI worker dir {self.dir}: {exc}")

    def status(self) -> dict:
        return {
            "jobs": [
                {
                    "job_id": job_id,
                    "state": job["state"],
                    "ends_at": job["running_since"] + self.serve_seconds
                    if job["running_since"]
                    else None,
                    # {"iqm_job_id", "status", "batches", "updated_at"} of the IQM job it is running
                    "iqm": job["iqm"]
                    if job.get("iqm")
                    and set(job["iqm"]["batches"]) & self._pending.keys()
                    else None,
                }
                for job_id, job in self.jobs.items()
            ],
            "batches": len(self._pending),
            "error": self.error,
        }

    # Supervision

    async def _supervise(self) -> None:
        while True:
            delay = config.LUMI_WORKER_POLL_SECONDS
            try:
                await self._step()
            except FirecrestException as exc:
                if lumi_jobs.is_auth_error(exc):
                    for future, _ in self._pending.values():
                        if not future.done():
                            future.set_exception(exc)
                    self._on_auth_error()
                    return
                logger.warning(f"LUMI {self.device} worker: {exc}")
                delay = max(delay, 10)
            except Exception as exc:
                logger.exception(f"LUMI {self.device} worker: {exc}")
                delay = max(delay, 10)
            if not self.jobs and not self._pending and not self._wanted():
                return
            await asyncio.sleep(delay)

    def _wanted(self) -> bool:
        return not self._halted and (bool(self._pending) or self._is_active())

    async def _step(self) -> None:
        await self._make_dirs()
        for job_id, job in list(self.jobs.items()):
            await self._update_job(job_id, job)
        if self._pending:
            # Status first, so players see "executing" before "done"
            for job_id, job in list(self.jobs.items()):
                if job["running_since"] is not None:
                    await self._read_iqm_status(job_id, job)
            await self._collect_results()

        now = time.monotonic()
        for batch_id, (future, deadline) in list(self._pending.items()):
            if now > deadline and not future.done():
                await self._fail(
                    batch_id,
                    LumiJobError(
                        f"No result from the {self.device} worker within "
                        f"{config.LUMI_JOB_TIMEOUT_SECONDS // 60} minutes"
                    ),
                )

        renew_at = self.serve_seconds - config.LUMI_WORKER_RENEW_SECONDS
        if self._wanted() and all(
            # A queued job counts as the successor
            job["running_since"] is not None
            and time.time() >= job["running_since"] + renew_at
            for job in self.jobs.values()
        ):
            await self._submit_job()

    async def _make_dirs(self) -> None:
        if not self._dirs_made:
            for sub in ("inbox", "outbox"):
                await self._client.mkdir(
                    config.FIRECREST_SYSTEM, f"{self.dir}/{sub}", create_parents=True
                )
            self._dirs_made = True

    async def _submit_job(self) -> None:
        job_dir = f"{self.dir}/jobs/{uuid.uuid4().hex}"
        job_id = await lumi_jobs.submit_runner_job(
            self._client,
            system=config.FIRECREST_SYSTEM,
            job_dir=job_dir,
            runner=self.runner,
            device=self.device,
            args=[
                "serve",
                "--device",
                self.device,
                "--dir",
                self.dir,
                "--seconds",
                str(self.serve_seconds),
            ],
            account=self.account,
            partition=self.partition,
            time_limit=config.LUMI_WORKER_TIME,
            job_name="entanglement-game-serve",
        )
        self.jobs[job_id] = {
            "state": "PENDING",
            "job_dir": job_dir,
            "running_since": None,
        }

    async def _update_job(self, job_id: str, job: dict) -> None:
        state = lumi_jobs.parse_state(
            await self._client.job_info(config.FIRECREST_SYSTEM, jobid=job_id)
        )
        if state != job["state"]:
            logger.info(f"LUMI {self.device} worker job {job_id}: {state}")
            job["state"] = state
        if state == "RUNNING" and job["running_since"] is None:
            job["running_since"] = time.time()
            self.error = None
        if state in OK_STATES or state in FAILED_STATES:
            del self.jobs[job_id]
            await self._job_ended(job_id, job)

    async def _job_ended(self, job_id: str, job: dict) -> None:
        system = config.FIRECREST_SYSTEM
        # Pick up results it wrote just before stopping
        if self._pending:
            await self._collect_results()

        error = None
        if job["state"] not in OK_STATES:
            stderr = await lumi_jobs.tail(
                self._client, system, f"{job['job_dir']}/stderr.log"
            )
            error = (
                f"Worker job {job_id} ended {job['state']}. stderr: {stderr[-1500:]}"
            )
            logger.warning(f"LUMI {self.device} {error}")
            self.error = error

        claimed = f"{self.dir}/claimed/{job_id}"
        try:
            unfinished = [
                entry["name"].rsplit("/", 1)[-1].removesuffix(".json")
                for entry in await self._client.list_files(system, claimed)
            ]
        except FirecrestException as exc:
            if lumi_jobs.is_auth_error(exc):
                raise
            unfinished = []
        for batch_id in unfinished:
            await self._fail(
                batch_id,
                LumiJobError(
                    error or f"Worker job {job_id} stopped while running the batch"
                ),
            )
        await self._rm(claimed)

        if error and not self.jobs:
            # Don't keep submitting workers that fail; the next batch tries again
            self._halted = True
            for batch_id in list(self._pending):
                await self._fail(batch_id, LumiJobError(error))

    async def _read_iqm_status(self, job_id: str, job: dict) -> None:
        try:
            text = await self._client.view(
                config.FIRECREST_SYSTEM, f"{self.dir}/status/{job_id}.json"
            )
        except FirecrestException as exc:
            if lumi_jobs.is_auth_error(exc):
                raise
            return  # no IQM job yet
        iqm = json.loads(text)
        old = job.get("iqm") or {}
        if (iqm["iqm_job_id"], iqm["status"]) != (
            old.get("iqm_job_id"),
            old.get("status"),
        ):
            logger.info(
                f"LUMI {self.device} worker job {job_id}: IQM job {iqm['iqm_job_id']} "
                f"({len(iqm['batches'])} batches) {iqm['status']}"
            )
        job["iqm"] = iqm
        # running_at stays set once the worker has seen it RUNNING, even if it is DONE by now
        if iqm.get("running_at"):
            for batch_id in iqm["batches"]:
                on_running = self._on_running.pop(batch_id, None)
                if on_running is not None:
                    await on_running()

    async def _collect_results(self) -> None:
        system = config.FIRECREST_SYSTEM
        outbox = f"{self.dir}/outbox"
        for entry in await self._client.list_files(system, outbox):
            name = entry["name"].rsplit("/", 1)[-1]
            if not name.endswith(".json"):
                continue
            path = f"{outbox}/{name}"
            future, _ = self._pending.get(name.removesuffix(".json"), (None, None))
            if future is not None and not future.done():
                result = json.loads(await self._client.view(system, path))
                if result.get("errors"):
                    future.set_exception(
                        LumiJobError(
                            f"LUMI {self.device} runner error: {'; '.join(result['errors'])}"
                        )
                    )
                else:
                    future.set_result(result)
            # Results nobody waits for any more (timed out) are dropped too
            await self._rm(path)

    async def _fail(self, batch_id: str, exc: Exception) -> None:
        future, _ = self._pending.get(batch_id, (None, None))
        if future is not None and not future.done():
            future.set_exception(exc)
        # Don't run it later if it is still waiting in the inbox
        await self._rm(f"{self.dir}/inbox/{batch_id}.json")

    async def _rm(self, path: str) -> None:
        try:
            await self._client.rm(config.FIRECREST_SYSTEM, path)
        except FirecrestException as exc:
            if lumi_jobs.is_auth_error(exc):
                raise

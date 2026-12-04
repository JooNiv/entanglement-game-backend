"""Running remote/bell_runner.py in Slurm jobs on LUMI through FireCREST.

Each job gets its own directory under the work dir. The job script (remote/job.sbatch)
loads the FiQCI module, selects the device and runs the runner, which writes result.json. The backend
polls the job and reads result.json back with FireCREST's `view`.
"""

import asyncio
import hashlib
import json
import logging
import re
import shlex
import time
import uuid
from pathlib import Path

from firecrest import FirecrestException

logger = logging.getLogger(__name__)

RUNNER_PATH = Path(__file__).resolve().parents[1] / "remote" / "bell_runner.py"
# Slurm script template, filled in with str.format by render_script()
JOB_TEMPLATE_PATH = RUNNER_PATH.parent / "job.sbatch"

# device -> DEVICES value for $RUN_SETUP (CSC docs, "Runtime identifiers")
HPC_DEVICES = {"q50": "q50", "q20": "radiance20"}

OK_STATES = {"COMPLETED"}
FAILED_STATES = {
    "FAILED",
    "CANCELLED",
    "TIMEOUT",
    "NODE_FAIL",
    "BOOT_FAIL",
    "OUT_OF_MEMORY",
    "PREEMPTED",
    "DEADLINE",
}

# Values interpolated into #SBATCH lines can't be shell-quoted, so they are validated instead
_SAFE_ACCOUNT = re.compile(r"^[A-Za-z0-9_-]+$")
_SAFE_PATH = re.compile(r"^/[A-Za-z0-9_./-]+$")
_SAFE_TIME = re.compile(r"^\d{1,2}:\d{2}:\d{2}$")


class LumiJobError(Exception):
    pass


def status_code(exc: Exception) -> int | None:
    """HTTP status of the failed FireCREST request, if known."""
    responses = (
        getattr(exc, "responses", None) or getattr(exc, "_responses", None) or []
    )
    return getattr(responses[-1], "status_code", None) if responses else None


def is_auth_error(exc: Exception) -> bool:
    return isinstance(exc, FirecrestException) and status_code(exc) in (401, 403)


def valid_account(account: str) -> bool:
    return bool(_SAFE_ACCOUNT.match(account or ""))


def valid_path(path: str) -> bool:
    return bool(_SAFE_PATH.match(path or "")) and ".." not in path


def runner_filename() -> str:
    """Content-addressed name, so a changed runner is uploaded instead of reusing a stale copy."""
    digest = hashlib.sha256(RUNNER_PATH.read_bytes()).hexdigest()[:12]
    return f"bell_runner-{digest}.py"


def render_script(
    *,
    job_dir: str,
    runner: str,
    device: str,
    args: list[str],
    account: str,
    partition: str,
    time_limit: str,
    job_name: str,
) -> str:
    if not valid_account(account) or not valid_account(partition):
        raise ValueError("Invalid Slurm account or partition")
    if not valid_path(job_dir) or not valid_path(runner):
        raise ValueError("Invalid job directory or runner path")
    if not _SAFE_TIME.match(time_limit):
        raise ValueError("Invalid Slurm time limit")
    if not valid_account(job_name):
        raise ValueError("Invalid job name")

    return JOB_TEMPLATE_PATH.read_text().format(
        job_name=job_name,
        account=account,
        partition=partition,
        time_limit=time_limit,
        job_dir=job_dir,
        devices=shlex.quote(HPC_DEVICES[device]),
        quoted_job_dir=shlex.quote(job_dir),
        command=" ".join(shlex.quote(a) for a in ["python", runner, *args]),
    )


def seconds(time_limit: str) -> int:
    """Seconds in a Slurm HH:MM:SS time limit."""
    hours, minutes, secs = (int(part) for part in time_limit.split(":"))
    return hours * 3600 + minutes * 60 + secs


async def submit_runner_job(
    client,
    *,
    system: str,
    job_dir: str,
    runner: str,
    device: str,
    args: list[str],
    account: str,
    partition: str,
    time_limit: str,
    job_name: str,
) -> str:
    """Submit a Slurm job that runs bell_runner.py with `args` in `job_dir`; returns the job id."""
    script = render_script(
        job_dir=job_dir,
        runner=runner,
        device=device,
        args=args,
        account=account,
        partition=partition,
        time_limit=time_limit,
        job_name=job_name,
    )
    await client.mkdir(system, job_dir, create_parents=True)
    resp = await client.submit(
        system,
        working_dir=job_dir,
        script_str=script,
        account=account,
        partition=partition,
    )
    job_id = str(resp["jobId"])
    logger.info(f"Submitted LUMI job {job_id} ({args[0]} on {device}) in {job_dir}")
    return job_id


def parse_state(jobs: list) -> str:
    """Slurm state of the first job in a FireCREST job_info response."""
    if not jobs:
        return "PENDING"  # not visible to Slurm queries yet
    job = jobs[0]
    status = job.get("status") or job.get("state") or {}
    state = (
        status.get("state", status.get("current"))
        if isinstance(status, dict)
        else status
    )
    if isinstance(state, list):
        state = state[0] if state else ""
    # e.g. "CANCELLED by 1234"
    return (str(state or "PENDING").split() or ["PENDING"])[0].upper()


async def tail(client, system: str, path: str) -> str:
    try:
        res = await client.tail(system, path, num_lines=20)
    except Exception:
        return ""
    if isinstance(res, dict):
        res = res.get("output", res)
        if isinstance(res, dict):
            res = res.get("content", res)
    return str(res)


async def run_runner_job(
    client,
    *,
    system: str,
    workdir: str,
    runner: str,
    device: str,
    command: str,
    extra_args: list[str],
    account: str,
    partition: str,
    time_limit: str,
    poll_seconds: float,
    timeout_seconds: float,
    keep_dirs: bool = False,
    on_update=None,
) -> dict:
    """Run one bell_runner command in a Slurm job and return its parsed result.json.

    `on_update(job_id, state)` is called after submission and on every state change.
    Raises LumiJobError if the job fails, times out, or the runner reports errors.
    FireCREST errors (including auth errors) propagate.
    """
    job_dir = f"{workdir}/jobs/{uuid.uuid4().hex}"
    job_id = await submit_runner_job(
        client,
        system=system,
        job_dir=job_dir,
        runner=runner,
        device=device,
        args=[
            command,
            "--device",
            device,
            *extra_args,
            "--out",
            f"{job_dir}/result.json",
        ],
        account=account,
        partition=partition,
        time_limit=time_limit,
        job_name=f"entanglement-game-{command}",
    )

    state = "PENDING"
    if on_update:
        on_update(job_id, state)

    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            new_state = parse_state(await client.job_info(system, jobid=job_id))
        except FirecrestException as exc:
            if is_auth_error(exc):
                raise
            logger.warning(f"Could not poll LUMI job {job_id}, retrying: {exc}")
            new_state = state
        if new_state != state:
            state = new_state
            logger.info(f"LUMI job {job_id}: {state}")
            if on_update:
                on_update(job_id, state)
        if state in OK_STATES or state in FAILED_STATES:
            break
        if time.monotonic() > deadline:
            try:
                await client.cancel_job(system, job_id)
            except Exception as exc:
                logger.warning(f"Could not cancel LUMI job {job_id}: {exc}")
            raise LumiJobError(
                f"LUMI job {job_id} did not finish within {int(timeout_seconds // 60)} minutes"
            )
        await asyncio.sleep(poll_seconds)

    try:
        text = await client.view(system, f"{job_dir}/result.json")
    except FirecrestException as exc:
        if is_auth_error(exc):
            raise
        stderr = await tail(client, system, f"{job_dir}/stderr.log")
        raise LumiJobError(
            f"LUMI job {job_id} ended {state} without a result. stderr: {stderr[-1500:]}"
        ) from exc

    result = json.loads(text)
    if result.get("errors"):
        raise LumiJobError(
            f"LUMI job {job_id} runner error: {'; '.join(result['errors'])} (job dir {job_dir})"
        )

    if not keep_dirs:
        try:
            await client.rm(system, job_dir)
        except Exception as exc:
            logger.info(f"Could not remove LUMI job dir {job_dir}: {exc}")
    return result

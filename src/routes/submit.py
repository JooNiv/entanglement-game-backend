import uuid

from fastapi import APIRouter, HTTPException, Request

from src import config, state
from src.backend import HPC_DEVICES, QubitMappingError, map_user_qubits
from src.lumi_session import manager as lumi_manager
from src.ratelimit import RateLimiter
from src.vlq_session import manager as vlq_manager

router = APIRouter()
submit_limiter = RateLimiter(config.SUBMIT_RATE_LIMIT_PER_MINUTE)


def parse_username(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(status_code=400, detail="Username is required")
    username = value.strip()
    if len(username) > config.MAX_USERNAME_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Username can be at most {config.MAX_USERNAME_LENGTH} characters",
        )
    if not username.isprintable():
        raise HTTPException(
            status_code=400, detail="Username contains invalid characters"
        )
    return username


def parse_qubit(value) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            pass
    raise HTTPException(status_code=400, detail="Qubits must be whole numbers")


def client_ip(request: Request) -> str:
    hops = config.TRUSTED_PROXY_HOPS
    if hops > 0:
        forwarded = [
            host.strip()
            for host in request.headers.get("x-forwarded-for", "").split(",")
            if host.strip()
        ]
        # Entries left of the ones our proxies added are set by the client
        if len(forwarded) >= hops:
            return forwarded[-hops]
    return request.client.host if request.client else "unknown"


@router.post("/submit")
async def submit(job: dict, request: Request):
    if state.PAUSED:
        raise HTTPException(
            status_code=503, detail="Job submission is currently paused"
        )
    if config.DEVICE == "vlq" and not vlq_manager.is_ready:
        raise HTTPException(
            status_code=503,
            detail="VLQ session expired, ask the admin to re-authenticate",
        )
    if config.DEVICE in HPC_DEVICES and not lumi_manager.is_ready:
        raise HTTPException(
            status_code=503,
            detail="LUMI session expired, ask the admin to reconnect",
        )

    if not submit_limiter.allow(client_ip(request)):
        raise HTTPException(
            status_code=429, detail="Too many submissions, try again in a minute"
        )
    if len(state.active_tasks) >= config.MAX_ACTIVE_TASKS:
        raise HTTPException(
            status_code=503, detail="Too many circuits queued, try again shortly"
        )

    username = parse_username(job.get("username"))
    if job.get("q1") is None or job.get("q2") is None:
        raise HTTPException(
            status_code=400, detail="Missing 'q1' or 'q2' in job submission"
        )
    q1 = parse_qubit(job["q1"])
    q2 = parse_qubit(job["q2"])
    if q1 == q2:
        raise HTTPException(status_code=400, detail="'q1' and 'q2' must be different")

    try:
        mapped_q1, mapped_q2 = map_user_qubits(q1, q2)
    except QubitMappingError as e:
        raise HTTPException(status_code=400, detail=str(e))

    task_id = str(uuid.uuid4())
    state.active_tasks.add(task_id)
    # LUMI jobs and the leaderboard use the user facing qubit numbers qb1 and qb2
    await state.transpile_queue.put(
        {
            "task_id": task_id,
            "username": username,
            "q1": mapped_q1,
            "q2": mapped_q2,
            "qb1": q1,
            "qb2": q2,
        }
    )
    state.mark_activity()
    return {"task_id": task_id}


@router.get("/get_paused")
async def get_paused():
    return {"paused": state.PAUSED}

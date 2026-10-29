from fastapi import APIRouter, Depends, HTTPException

from src.routes.admin import require_token
from src.vlq_session import manager as vlq_manager

router = APIRouter(prefix="/vlq")


@router.post("/auth/start")
async def start_auth(body: dict, _: bool = Depends(require_token)):
    project = (body.get("project") or "").strip()
    resource = (body.get("resource") or "").strip()
    if not project or not resource:
        raise HTTPException(status_code=400, detail="Missing project or resource")
    try:
        return await vlq_manager.start(project, resource)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.get("/auth/status")
def auth_status(_: bool = Depends(require_token)):
    return vlq_manager.status()


@router.post("/auth/cancel")
def cancel_auth(_: bool = Depends(require_token)):
    vlq_manager.cancel()
    return vlq_manager.status()


@router.post("/auth/logout")
async def logout(_: bool = Depends(require_token)):
    await vlq_manager.logout()
    return vlq_manager.status()

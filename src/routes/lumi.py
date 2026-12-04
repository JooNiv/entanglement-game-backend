from fastapi import APIRouter, Depends, HTTPException

from src.backend import HPC_DEVICES
from src.lumi_session import LumiSessionExpired
from src.lumi_session import manager as lumi_manager
from src.routes.admin import require_token

router = APIRouter(prefix="/lumi")


@router.post("/auth/connect")
async def connect(body: dict, _: bool = Depends(require_token)):
    try:
        return await lumi_manager.connect(
            body.get("token"), body.get("account"), body.get("partition")
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.get("/auth/status")
def auth_status(_: bool = Depends(require_token)):
    return lumi_manager.status()


@router.post("/auth/logout")
async def logout(_: bool = Depends(require_token)):
    await lumi_manager.logout()
    return lumi_manager.status()


@router.post("/refresh_layout")
async def refresh_layout(body: dict, _: bool = Depends(require_token)):
    device = body.get("device")
    if device not in HPC_DEVICES:
        raise HTTPException(status_code=400, detail=f"Unknown LUMI device '{device}'")
    try:
        lumi_manager.refresh_layout(device)
    except LumiSessionExpired:
        raise HTTPException(status_code=409, detail="Connect to LUMI first")
    return lumi_manager.status()

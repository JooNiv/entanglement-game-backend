import logging

from fastapi import APIRouter, Depends, HTTPException

from src import config, state
from src.backend import QubitMappingError, max_user_qubit
from src.backend import set_device as backend_set_device
from src.routes.admin import require_token
from src.vlq_session import manager as vlq_manager

router = APIRouter()


@router.post("/set_device")
def set_device(body: dict, _: bool = Depends(require_token)):
    device = body.get("device")
    if not device:
        raise HTTPException(status_code=400, detail="Missing device")
    if device == "vlq" and not vlq_manager.is_ready:
        return {"device": config.DEVICE, "error": "Authenticate VLQ first"}
    res = backend_set_device(device)
    logging.info(f"Set device: {res}")
    return res


@router.get("/get_device")
def get_device():
    try:
        max_qubit = max_user_qubit()
    except QubitMappingError:
        max_qubit = None
    return {"device": config.DEVICE, "max_qubit": max_qubit}


@router.post("/toggle_pause")
def toggle_pause(_: bool = Depends(require_token)):
    state.PAUSED = not state.PAUSED
    if not state.PAUSED:
        # Resuming restarts the inactivity timer, otherwise the game would be paused again right away
        state.mark_activity()
    return {"paused": state.PAUSED}

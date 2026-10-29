import asyncio
import logging
import time

from src import config, state
from src.vlq_session import manager as vlq_manager

logger = logging.getLogger(__name__)


async def check_idle(now=None):
    """Pause the game, and later end the VLQ session, when no circuits have come in for a while."""
    now = time.time() if now is None else now
    idle = now - state.last_activity

    if idle >= config.IDLE_PAUSE_SECONDS and not state.PAUSED:
        state.PAUSED = True
        logger.info(f"No submissions for {int(idle // 60)} minutes, pausing the game")

    if idle >= config.IDLE_END_VLQ_SECONDS and vlq_manager.state in (
        "ready",
        "expired",
    ):
        logger.info(
            f"No submissions for {int(idle // 60)} minutes, ending the VLQ session"
        )
        # Logging out also switches the backend to the simulator
        await vlq_manager.logout()


async def idle_worker():
    while True:
        await asyncio.sleep(config.IDLE_CHECK_SECONDS)
        try:
            await check_idle()
        except Exception as e:
            logger.exception(f"Idle check failed: {e}")

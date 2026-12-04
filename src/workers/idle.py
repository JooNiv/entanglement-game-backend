import asyncio
import logging
import time

from src import config, state
from src.lumi_session import manager as lumi_manager

logger = logging.getLogger(__name__)


async def check_idle(now=None):
    """Pause the game, and later end the LUMI session, when no circuits have come in for a while."""
    now = time.time() if now is None else now
    idle = now - state.last_activity

    if idle >= config.IDLE_PAUSE_SECONDS and not state.PAUSED:
        state.PAUSED = True
        logger.info(f"No submissions for {int(idle // 60)} minutes, pausing the game")

    if idle >= config.IDLE_END_SESSION_SECONDS and lumi_manager.state in (
        "ready",
        "expired",
    ):
        # Logging out also switches the backend to the simulator
        logger.info(
            f"No submissions for {int(idle // 60)} minutes, ending the LUMI session"
        )
        await lumi_manager.logout()


async def idle_worker():
    while True:
        await asyncio.sleep(config.IDLE_CHECK_SECONDS)
        try:
            await check_idle()
        except Exception as e:
            logger.exception(f"Idle check failed: {e}")

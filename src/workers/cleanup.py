import asyncio
import logging

from src import config, state
from src.routes.submit import submit_limiter


def cleanup():
    state.prune_finished_tasks(config.TASK_RESULT_TTL_SECONDS)
    state.prune_tokens()
    submit_limiter.prune()


async def cleanup_worker():
    while True:
        await asyncio.sleep(config.CLEANUP_INTERVAL_SECONDS)
        try:
            cleanup()
        except Exception as e:
            logging.exception(f"Cleanup failed: {e}")

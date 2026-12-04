import asyncio
import time

# runtime shared state
connected = {}  # task_id -> websocket
transpile_queue = asyncio.Queue()
task_queue = asyncio.Queue()

pending_results = {}
pending_transpiled = {}
pending_statuses = {}
transpiled_images = {}

active_tasks = set()
# Finish time of each finished task, used to drop its stored messages later
finished_tasks = {}

circuit_batch = []
batch_lock = asyncio.Lock()

leaderboard = []

PAUSED = False
TOKENS = {}
show_qubits = False

# Time of the last circuit submission, device change or resume (see src/workers/idle.py)
last_activity = time.time()


def mark_activity():
    global last_activity
    last_activity = time.time()


def finish_task(task_id):
    active_tasks.discard(task_id)
    finished_tasks[task_id] = time.time()


def prune_finished_tasks(max_age_seconds, now=None):
    now = time.time() if now is None else now
    for task_id, finished_at in list(finished_tasks.items()):
        if now - finished_at >= max_age_seconds:
            del finished_tasks[task_id]
            for store in (
                pending_results,
                pending_transpiled,
                pending_statuses,
                transpiled_images,
            ):
                store.pop(task_id, None)


def prune_tokens(now=None):
    now = time.time() if now is None else now
    for token, expires_at in list(TOKENS.items()):
        if expires_at < now:
            del TOKENS[token]

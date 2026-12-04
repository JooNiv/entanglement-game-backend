import asyncio
import logging
import time

from qiskit.providers import JobStatus
from qiskit.providers.jobstatus import JOB_FINAL_STATES

import src.backend as backend_module
from src import config, state
from src.config import BATCH_INTERVAL_SECONDS, BATCH_MAX_CIRCUITS, MAX_LEADERBOARD_SIZE
from src.lumi_session import LumiSessionExpired
from src.lumi_session import manager as lumi_manager
from src.vlq_session import VLQSessionExpired
from src.vlq_session import manager as vlq_manager


async def batch_worker():
    """Periodically flush the circuit_batch into sub-batches (max BATCH_MAX_CIRCUITS each)
    and execute each sub-batch with a separate backend.run call. Sub-batches run
    concurrently (up to MAX_CONCURRENT_JOBS) so a slow job doesn't hold up later flushes.
    Results are routed back to their originating task_id.
    """
    loop = asyncio.get_running_loop()
    semaphore = asyncio.Semaphore(config.MAX_CONCURRENT_JOBS)
    running = set()

    while True:
        start = loop.time()

        # While every job slot is busy, leave circuits queued so they go into one bigger
        # job when a slot frees up, instead of many small jobs waiting for a slot
        if semaphore.locked():
            await asyncio.sleep(BATCH_INTERVAL_SECONDS)
            continue

        # Grab and clear the full queue atomically
        async with state.batch_lock:
            all_items = list(state.circuit_batch)
            state.circuit_batch.clear()

        if all_items:
            total = len(all_items)
            logging.info(
                f"Flushing {total} circuits from circuit_batch (max {BATCH_MAX_CIRCUITS} per run)"
            )

            # Split into sub-batches of at most BATCH_MAX_CIRCUITS
            sub_batches = [
                all_items[i : i + BATCH_MAX_CIRCUITS]
                for i in range(0, total, BATCH_MAX_CIRCUITS)
            ]

            for batch in sub_batches:
                task = asyncio.create_task(process_batch(batch, semaphore))
                running.add(task)
                task.add_done_callback(running.discard)

        # Sleep only the remainder of the interval.
        elapsed = loop.time() - start
        await asyncio.sleep(max(0, BATCH_INTERVAL_SECONDS - elapsed))


async def process_batch(batch, semaphore):
    """Run one sub-batch with a single backend.run call and dispatch its results."""
    async with semaphore:
        batch_size = len(batch)
        device = config.DEVICE
        is_vlq = device == "vlq"
        is_hpc = device in backend_module.HPC_DEVICES

        try:
            if is_vlq:
                vlq_manager.check_session()
            elif is_hpc:
                lumi_manager.check_session()
        except (VLQSessionExpired, LumiSessionExpired) as e:
            # Keep the circuits queued until the admin re-authenticates
            await requeue(batch, f"{device} session unavailable: {e}")
            return

        logging.info(f"Submitting sub-batch of {batch_size} circuits to backend.run")

        # Players see their circuits as queued until the quantum computer reports the job RUNNING
        async def on_running():
            await mark_executing(batch)

        # Read the backend now so a backend from a new login is picked up
        backend = backend_module.backend

        if is_hpc:
            # LUMI jobs build the circuits themselves from the user-facing qubit numbers
            pairs = [[t["qb1"], t["qb2"]] for t in batch]
            try:
                results_list = await lumi_manager.run_bell_batch(
                    device, pairs, config.SHOTS, on_running=on_running
                )
            except LumiSessionExpired as e:
                await requeue(batch, f"LUMI session expired: {e}")
                return
            except Exception as e:
                logging.exception(f"LUMI run failed: {e}")
                results_list = [{} for _ in range(batch_size)]
            await dispatch_results(batch, normalize_results(results_list, batch_size))
            logging.info(f"Finished LUMI run for {batch_size} circuits")
            return

        # Prepare list of transpiled circuits
        circuits = [t["transpiled"] for t in batch]
        loop = asyncio.get_running_loop()

        def run():
            job = backend.run(circuits, shots=config.SHOTS)
            wait_until_running(
                job, lambda: asyncio.run_coroutine_threadsafe(on_running(), loop)
            )
            if is_vlq:
                return job.result(timeout_secs=config.VLQ_JOB_TIMEOUT_SECONDS)
            return job.result()

        try:
            # Run the batch in a thread to not block the event loop
            run_ret = await asyncio.to_thread(run)
        except Exception as e:
            logging.exception(f"Sub-batched run failed: {e}")
            # On failure, create empty results for all tasks in this sub-batch
            results_list = [{} for _ in range(batch_size)]
        else:
            results_list = normalize_results(run_ret, batch_size)

        await dispatch_results(batch, results_list)
        logging.info(f"Finished sub-batched run for {batch_size} circuits")


def wait_until_running(job, on_running, poll_seconds=1.0):
    """Block until job.status() reports RUNNING, then call on_running().

    Returns without calling it if the job reaches a final state first (e.g. it ran between
    two polls) or its status can't be read; job.result() then still waits for the job.
    """
    while True:
        try:
            status = job.status()
        except Exception as e:
            logging.warning(f"Could not get the job status: {e}")
            return
        if status == JobStatus.RUNNING:
            on_running()
            return
        if status in JOB_FINAL_STATES:
            return
        time.sleep(poll_seconds)


async def mark_executing(batch):
    """Tell the batch's players that their circuits are running on the quantum computer."""
    for t in batch:
        tid = t["task_id"]
        state.pending_statuses.setdefault(tid, []).append({"status": "executing"})
        ws = state.connected.get(tid)
        if ws:
            try:
                await ws.send_json({"status": "executing"})
            except Exception as e:
                logging.info(f"Could not send 'executing' to {tid}: {e}")


async def requeue(batch, reason):
    logging.warning(f"Re-queueing {len(batch)} circuits: {reason}")
    async with state.batch_lock:
        state.circuit_batch[:0] = batch


def normalize_results(run_ret, batch_size):
    """Normalize a backend result to a list of counts dicts in submission order."""
    results_list = []
    try:
        if hasattr(run_ret, "get_counts"):
            counts = run_ret.get_counts()
            if isinstance(counts, dict):
                results_list = [counts]
            else:
                results_list = list(counts)
        elif isinstance(run_ret, list):
            for elem in run_ret:
                if hasattr(elem, "get_counts"):
                    try:
                        results_list.append(elem.get_counts())
                    except Exception:
                        results_list.append({})
                else:
                    results_list.append(elem)
        elif isinstance(run_ret, dict):
            results_list = [run_ret]
        else:
            if hasattr(run_ret, "results"):
                for r in run_ret.results:
                    if hasattr(r, "get_counts"):
                        try:
                            results_list.append(r.get_counts())
                        except Exception:
                            results_list.append({})
                    else:
                        results_list.append(r)
            else:
                results_list = [run_ret]
    except Exception as e:
        logging.exception(f"Error normalizing sub-batched run result: {e}")
        results_list = [{} for _ in range(batch_size)]

    # If the backend returned fewer results than expected, pad with empty dicts
    if len(results_list) < batch_size:
        results_list.extend([{}] * (batch_size - len(results_list)))
    return results_list


async def dispatch_results(batch, results_list):
    """Send results to the tasks' websockets and update the leaderboard."""
    for i, t in enumerate(batch):
        tid = t["task_id"]
        result = results_list[i] if i < len(results_list) else {}
        state.pending_results[tid] = result
        state.finish_task(tid)

        # Send done to connected websocket if present
        ws = state.connected.get(tid)
        if ws:
            try:
                await ws.send_json({"status": "done", "result": result})
                await ws.close()
            except Exception as e:
                logging.info(f"Could not send 'done' to {tid}: {e}")

        # Update leaderboard
        state.leaderboard.append(
            {
                "username": t.get("username"),
                "q1": str(t["qb1"]),
                "q2": str(t["qb2"]),
                "result": result,
                "image": state.transpiled_images.get(tid),
            }
        )

        state.leaderboard.sort(
            key=lambda x: x["result"].get("00", 0) + x["result"].get("11", 0),
            reverse=True,
        )

        logging.info([(x["username"], x["result"]) for x in state.leaderboard])

        if len(state.leaderboard) > MAX_LEADERBOARD_SIZE:
            state.leaderboard.pop()

        state.transpiled_images.pop(tid, None)

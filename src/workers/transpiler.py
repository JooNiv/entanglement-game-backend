import asyncio
import base64
import io
import logging

import matplotlib.pyplot as plt
from qiskit import QuantumCircuit

import src.backend as backend_module
from src import state
from src.utils import remove_idle_qwires


async def add_to_batch(task_id, username, q1, q2, qb1, qb2, transpiled):
    async with state.batch_lock:
        state.circuit_batch.append(
            {
                "task_id": task_id,
                "username": username,
                "q1": q1,
                "q2": q2,
                "qb1": qb1,
                "qb2": qb2,
                "transpiled": transpiled,
            }
        )

    logging.info(
        f"Added task {task_id} to batch (batch size now: {len(state.circuit_batch)})"
    )


async def transpile_circuit(task_id, username, q1, q2):
    state.pending_transpiled.setdefault(task_id, []).append({"status": "transpiling"})

    # Try to send an immediate 'transpiling' update if the websocket is
    # already connected
    ws = state.connected.get(task_id)
    if ws:
        try:
            await ws.send_json({"status": "transpiling"})
        except Exception as e:
            logging.info(f"Could not send 'transpiling' to {task_id}: {e}")

    qc = QuantumCircuit(2, 2)
    qc.h(0)
    qc.cx(0, 1)
    qc.measure([0, 1], [0, 1])

    # Offload the blocking transpile call to the default threadpool
    loop = asyncio.get_running_loop()
    try:
        transpiled = await loop.run_in_executor(
            None, lambda: backend_module.transpile_for_backend(qc, [q1, q2])
        )
        # remove_idle_qwires edits the circuit's qubit list in place, which leaves it
        # inconsistent for execution, so only use it on a copy for drawing.
        drawn = remove_idle_qwires(transpiled.copy())
    except Exception as e:
        logging.exception(f"Transpile failed for task {task_id}: {e}")
        raise

    logging.info(f"Transpiled circuit from task: {task_id}")

    msg = {"status": "transpiled"}

    try:
        # Rendering can also be blocking, so run in executor.
        def render_image(circuit):
            fig = circuit.draw(output="mpl")
            buf = io.BytesIO()
            fig.savefig(buf, format="png", bbox_inches="tight")
            plt.close(fig)
            buf.seek(0)
            return base64.b64encode(buf.getvalue()).decode("ascii")

        img_b64 = await loop.run_in_executor(None, lambda: render_image(drawn))
        msg["image"] = f"data:image/png;base64,{img_b64}"
        state.transpiled_images[task_id] = msg["image"]

        logging.info(f"Rendered circuit image for task: {task_id}")
    except Exception as e:
        logging.info(f"Error rendering circuit image for task {task_id}: {e}")
        msg["image_error"] = str(e)

    # Append the final transpiled payload (may include the rendered image).
    state.pending_transpiled.setdefault(task_id, []).append(msg)

    # If the client is already connected, try to send the final message now.
    ws = state.connected.get(task_id)
    if ws:
        try:
            await ws.send_json(msg)
        except Exception as e:
            logging.info(f"Could not send 'transpiled' to {task_id}: {e}")
    return transpiled


async def report_failure(task_id):
    state.pending_results[task_id] = {}
    state.finish_task(task_id)
    ws = state.connected.get(task_id)
    if ws:
        try:
            await ws.send_json(
                {
                    "status": "done",
                    "result": {},
                    "error": "Transpilation failed",
                }
            )
            await ws.close()
        except Exception as e:
            logging.info(f"Could not send transpile failure to {task_id}: {e}")


async def handle_task(task):
    task_id = task["task_id"]
    try:
        transpiled = await transpile_circuit(
            task_id, task["username"], task["q1"], task["q2"]
        )
    except Exception:
        await report_failure(task_id)
        return

    # Add the transpiled circuit to the batch for periodic execution
    await add_to_batch(
        task_id,
        task["username"],
        task["q1"],
        task["q2"],
        task["qb1"],
        task["qb2"],
        transpiled,
    )


async def transpile_worker():
    while True:
        task = await state.transpile_queue.get()
        try:
            await handle_task(task)
        except Exception as e:
            # Don't let one bad task kill the worker
            logging.exception(f"Handling task {task.get('task_id')} failed: {e}")
            state.finish_task(task.get("task_id"))
        finally:
            state.transpile_queue.task_done()

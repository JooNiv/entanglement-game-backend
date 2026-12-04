"""Runner for the entanglement game on LUMI.

The backend uploads this file to LUMI through FireCREST and runs it in a Slurm job,
after `module load fiqci-vtt-qiskit` and `source $RUN_SETUP`. It must not import from
the backend's `src` package.

Only qubit numbers are passed in (never circuits), so the job payload stays tiny and the
runner only ever executes Bell-state circuits.

    python bell_runner.py run --device q50 --pairs '[[1, 2], [3, 4]]' --shots 1000 --out result.json
    python bell_runner.py architecture --device q50 --out architecture.json
    python bell_runner.py serve --device q50 --dir /scratch/.../workers/q50-1a2b --seconds 6900

The output file of `run` and `architecture` is always written, with an "errors" list if
something went wrong.

`serve` loads the backend once and then runs the batches the backend uploads to
<dir>/inbox/<batch>.json ({"pairs": [[1, 2]], "shots": 1000}) until --seconds have passed.
A batch is claimed by renaming it to <dir>/claimed/<Slurm job id>/, so several serve jobs
can share an inbox, and its result (same format as `run`) is written to <dir>/outbox/<batch>.json.
All batches waiting in the inbox are run together in one IQM job. Whenever that job's status
(job.status(): QUEUED, RUNNING, DONE, ...) changes, it is written to
<dir>/status/<Slurm job id>.json together with the IQM job id, the batch ids and
running_at, the time it was first seen RUNNING.
"""

import argparse
import functools
import json
import os
import platform
import sys
import time
import traceback

# device -> (Cortex URL environment variable set by $RUN_SETUP, IQMProvider quantum_computer)
DEVICES = {
    "q50": ("Q50_CORTEX_URL", "q50"),
    "q20": ("Q20_CORTEX_URL", "radiance20"),
}


def get_backend(device, fake=False):
    if fake:
        from iqm.qiskit_iqm import IQMFakeAphrodite

        return IQMFakeAphrodite()

    from iqm.qiskit_iqm import IQMProvider

    url_env, quantum_computer = DEVICES[device]
    url = os.environ.get(url_env)
    if not url:
        raise RuntimeError(
            f"{url_env} is not set; did $RUN_SETUP run with DEVICES={quantum_computer}?"
        )
    return IQMProvider(url, quantum_computer=quantum_computer).get_backend()


def bell_circuit():
    from qiskit import QuantumCircuit

    qc = QuantumCircuit(2, 2)
    qc.h(0)
    qc.cx(0, 1)
    qc.measure([0, 1], [0, 1])
    return qc


def check_pairs(pairs):
    if not isinstance(pairs, list) or not all(
        isinstance(p, list) and len(p) == 2 and all(isinstance(q, int) for q in p)
        for p in pairs
    ):
        raise ValueError("pairs must be a JSON list of [int, int] pairs")
    return pairs


def cmd_run(args):
    pairs = check_pairs(json.loads(args.pairs))
    return run_pairs(get_backend(args.device, args.fake), pairs, args.shots)


def wait_for(job, on_status, poll=1.0):
    """Call on_status(status name) whenever the job's status changes, until it is final."""
    from qiskit.providers.jobstatus import JOB_FINAL_STATES

    last = None
    while True:
        try:
            status = job.status()
        except Exception as exc:
            # job.result() still waits for it
            print(f"Could not get the IQM job status: {exc}", file=sys.stderr)
            return
        if status != last:
            on_status(status.name)
            last = status
        if status in JOB_FINAL_STATES:
            return
        time.sleep(poll)


def run_pairs(backend, pairs, shots, on_status=None):
    """Run Bell circuits on the pairs; on_status(IQM job id, status name) tracks the IQM job."""
    from qiskit import transpile

    counts = [{} for _ in pairs]
    pair_errors = {}
    circuits, slots = [], []
    for i, (q1, q2) in enumerate(pairs):
        try:
            layout = [
                backend.qubit_name_to_index(f"QB{q1}"),
                backend.qubit_name_to_index(f"QB{q2}"),
            ]
            circuits.append(
                transpile(bell_circuit(), backend=backend, initial_layout=layout)
            )
            slots.append(i)
        except Exception as exc:
            # e.g. an unavailable qubit; the other pairs still run
            pair_errors[i] = f"QB{q1}-QB{q2}: {exc}"

    result = {"counts": counts, "pair_errors": pair_errors, "shots": shots}
    if circuits:
        job = backend.run(circuits, shots=shots)
        result["iqm_job_id"] = str(getattr(job, "job_id", lambda: None)())
        if on_status is not None:
            wait_for(job, lambda status: on_status(result["iqm_job_id"], status))
        job_result = job.result()
        job_counts = job_result.get_counts()
        if isinstance(job_counts, dict):
            job_counts = [job_counts]
        for slot, c in zip(slots, job_counts):
            counts[slot] = dict(c)
        calibration = getattr(
            getattr(backend, "architecture", None), "calibration_set_id", None
        )
        result["calibration_set_id"] = str(calibration) if calibration else None
    return result


def cmd_architecture(args):
    backend = get_backend(args.device, args.fake)
    qubits = [backend.index_to_qubit_name(i) for i in range(backend.num_qubits)]
    coupling = sorted(
        {
            tuple(sorted((qubits[a], qubits[b])))
            for a, b in backend.coupling_map.get_edges()
        }
    )
    calibration = getattr(
        getattr(backend, "architecture", None), "calibration_set_id", None
    )
    return {
        "qubits": qubits,
        "coupling": [list(edge) for edge in coupling],
        "basis_gates": sorted(backend.target.operation_names),
        "calibration_set_id": str(calibration) if calibration else None,
        "fetched_at": time.time(),
    }


def write_json(path, data):
    """Write atomically, so a reader never sees a partial file."""
    tmp = os.path.join(os.path.dirname(path), f".{os.path.basename(path)}.tmp")
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def claim_batches(inbox, claimed):
    batches = []
    for name in sorted(os.listdir(inbox)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(inbox, name)
        try:
            with open(path) as f:
                request = json.load(f)
        except (OSError, ValueError):
            continue  # claimed by another worker, or still being uploaded
        try:
            os.rename(path, os.path.join(claimed, name))
        except FileNotFoundError:
            continue  # claimed by another worker
        batches.append((name.removesuffix(".json"), request))
    return batches


def run_batches(backend, batches, report=None):
    """Run the batches as one IQM job per shot count; returns {batch id: result}.

    report(batch ids, IQM job id, status name) is called whenever an IQM job's status changes.
    """
    results, groups = {}, {}
    for batch_id, request in batches:
        try:
            check_pairs(request.get("pairs"))
            shots = int(request.get("shots", 1000))
        except Exception as exc:
            results[batch_id] = {"errors": [f"Invalid batch: {exc}"]}
            continue
        groups.setdefault(shots, []).append((batch_id, request["pairs"]))

    for shots, group in groups.items():
        pairs = [pair for _, batch_pairs in group for pair in batch_pairs]
        on_status = report and functools.partial(report, [b for b, _ in group])
        try:
            result = run_pairs(backend, pairs, shots, on_status)
        except Exception as exc:
            for batch_id, _ in group:
                results[batch_id] = {"errors": [f"{type(exc).__name__}: {exc}"]}
            continue
        start = 0
        for batch_id, batch_pairs in group:
            end = start + len(batch_pairs)
            results[batch_id] = {
                **result,
                "counts": result["counts"][start:end],
                "pair_errors": {
                    i - start: e
                    for i, e in result["pair_errors"].items()
                    if start <= i < end
                },
                "errors": [],
            }
            start = end
    return results


def cmd_serve(args):
    backend = get_backend(args.device, args.fake)
    job_id = os.environ.get("SLURM_JOB_ID", str(os.getpid()))
    inbox = os.path.join(args.dir, "inbox")
    outbox = os.path.join(args.dir, "outbox")
    claimed = os.path.join(args.dir, "claimed", job_id)
    status_dir = os.path.join(args.dir, "status")
    for path in (inbox, outbox, claimed, status_dir):
        os.makedirs(path, exist_ok=True)

    running_at = {}  # IQM job id -> when it was first seen RUNNING

    def report(batch_ids, iqm_job_id, status):
        if status == "RUNNING":
            running_at.setdefault(iqm_job_id, time.time())
        write_json(
            os.path.join(status_dir, f"{job_id}.json"),
            {
                "iqm_job_id": iqm_job_id,
                "status": status,
                "batches": batch_ids,
                "running_at": running_at.get(iqm_job_id),
                "updated_at": time.time(),
            },
        )
        print(f"IQM job {iqm_job_id} ({len(batch_ids)} batches): {status}", flush=True)

    deadline = time.time() + args.seconds
    print(f"Serving {args.device} from {args.dir} for {args.seconds} s", flush=True)
    while time.time() < deadline:
        batches = claim_batches(inbox, claimed)
        if not batches:
            time.sleep(args.poll)
            continue
        started = time.time()
        for batch_id, result in run_batches(backend, batches, report).items():
            write_json(os.path.join(outbox, f"{batch_id}.json"), result)
            os.remove(os.path.join(claimed, f"{batch_id}.json"))
        print(
            f"Ran {len(batches)} batches in {time.time() - started:.1f} s", flush=True
        )
    print("Time limit reached, stopping", flush=True)


def versions():
    found = {"python": platform.python_version()}
    for name in ("qiskit", "iqm.qiskit_iqm"):
        try:
            module = __import__(name, fromlist=["__version__"])
            found[name] = getattr(module, "__version__", "unknown")
        except Exception:
            found[name] = "not importable"
    return found


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "architecture", "serve"):
        p = sub.add_parser(name)
        p.add_argument("--device", choices=sorted(DEVICES), required=True)
        p.add_argument(
            "--fake", action="store_true", help="use IQMFakeAphrodite (local testing)"
        )
    for name in ("run", "architecture"):
        sub.choices[name].add_argument("--out", required=True)
    sub.choices["run"].add_argument("--pairs", required=True)
    sub.choices["run"].add_argument("--shots", type=int, default=1000)
    sub.choices["serve"].add_argument("--dir", required=True)
    sub.choices["serve"].add_argument("--seconds", type=float, required=True)
    sub.choices["serve"].add_argument(
        "--poll", type=float, default=0.5, help="seconds between inbox checks"
    )
    args = parser.parse_args(argv)

    if args.command == "serve":
        # Errors end the job; the backend reads them from stderr.log
        cmd_serve(args)
        return 0

    try:
        output = cmd_run(args) if args.command == "run" else cmd_architecture(args)
        output["errors"] = []
        code = 0
    except Exception as exc:
        output = {
            "errors": [f"{type(exc).__name__}: {exc}"],
            "traceback": traceback.format_exc(),
            "versions": versions(),
        }
        code = 1

    with open(args.out, "w") as f:
        json.dump(output, f)
    return code


if __name__ == "__main__":
    sys.exit(main())

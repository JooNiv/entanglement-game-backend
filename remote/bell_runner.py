"""Runner for the entanglement game on LUMI.

The backend uploads this file to LUMI through FireCREST and runs it in a Slurm job,
after `module load fiqci-vtt-qiskit` and `source $RUN_SETUP`. It must not import from
the backend's `src` package.

Only qubit numbers are passed in (never circuits), so the job payload stays tiny and the
runner only ever executes Bell-state circuits.

    python bell_runner.py run --device q50 --pairs '[[1, 2], [3, 4]]' --shots 1000 --out result.json
    python bell_runner.py architecture --device q50 --out architecture.json

The output file is always written, with an "errors" list if something went wrong.
"""

import argparse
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


def cmd_run(args):
    from qiskit import transpile

    pairs = json.loads(args.pairs)
    if not isinstance(pairs, list) or not all(
        isinstance(p, list) and len(p) == 2 and all(isinstance(q, int) for q in p)
        for p in pairs
    ):
        raise ValueError("--pairs must be a JSON list of [int, int] pairs")

    backend = get_backend(args.device, args.fake)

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

    result = {"counts": counts, "pair_errors": pair_errors, "shots": args.shots}
    if circuits:
        job = backend.run(circuits, shots=args.shots)
        job_result = job.result()
        job_counts = job_result.get_counts()
        if isinstance(job_counts, dict):
            job_counts = [job_counts]
        for slot, c in zip(slots, job_counts):
            counts[slot] = dict(c)
        result["iqm_job_id"] = str(getattr(job, "job_id", lambda: None)())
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
    for name in ("run", "architecture"):
        p = sub.add_parser(name)
        p.add_argument("--device", choices=sorted(DEVICES), required=True)
        p.add_argument("--out", required=True)
        p.add_argument(
            "--fake", action="store_true", help="use IQMFakeAphrodite (local testing)"
        )
    sub.choices["run"].add_argument("--pairs", required=True)
    sub.choices["run"].add_argument("--shots", type=int, default=1000)
    args = parser.parse_args(argv)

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

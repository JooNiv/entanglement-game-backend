import logging
from types import SimpleNamespace

from iqm.qiskit_iqm import IQMFakeAphrodite
from qiskit import transpile
from qiskit.circuit.library import get_standard_gate_name_mapping
from qiskit.transpiler import CouplingMap, Target

from src import config, state

logger = logging.getLogger(__name__)

# Devices reached through LUMI/FireCREST (see src/lumi_session.py)
HPC_DEVICES = ("q50", "q20")


class HPCDevice:
    """Local stand-in for a LUMI quantum computer, built from the layout fetched from it.

    Only used to validate qubit numbers and transpile the circuit image; the circuits
    are built and run on LUMI by remote/bell_runner.py.
    """

    def __init__(self, name: str, layout: dict):
        qubits = list(layout["qubits"])
        self.name = name
        self.architecture = SimpleNamespace(qubits=qubits)
        self._qb_to_idx = {qb: i for i, qb in enumerate(qubits)}
        self._idx_to_qb = dict(enumerate(qubits))

        edges = []
        for a, b in layout["coupling"]:
            i, j = self._qb_to_idx[a], self._qb_to_idx[b]
            edges += [(i, j), (j, i)]
        known = get_standard_gate_name_mapping()
        basis = [g for g in layout["basis_gates"] if g in known]
        if "measure" not in basis:
            basis.append("measure")
        self.target = Target.from_configuration(
            basis_gates=basis, num_qubits=len(qubits), coupling_map=CouplingMap(edges)
        )


# Module-level state
backend = None  # will hold a qaas QBackendIQM (VLQ), HPCDevice (LUMI) or IQMFakeAphrodite instance
_simulator = None
_hpc_backends = {}  # device name -> HPCDevice, once its layout has been loaded
_vlq_backend = (
    None  # last connected VLQ backend, kept so the admin can switch back to it
)


def init_backend(test: bool | None = None) -> None:
    """
    Initialize the module-level backend. The app always starts on the simulator;
    VLQ is enabled once an admin authenticates (see src/vlq_session.py).
    """
    if test is not None:
        config.TEST = test
    use_simulator()


def use_simulator() -> None:
    global backend, _simulator
    if _simulator is None:
        _simulator = IQMFakeAphrodite()
    backend = _simulator
    config.DEVICE = "simulator"
    state.mark_activity()
    logger.info("Using simulator backend")


def use_vlq(qbackend) -> None:
    global backend, _vlq_backend
    _vlq_backend = qbackend
    backend = qbackend
    config.DEVICE = "vlq"
    state.mark_activity()
    logger.info("Using VLQ backend")


def clear_vlq() -> None:
    """Forget the VLQ backend and fall back to the simulator if it was active."""
    global _vlq_backend
    _vlq_backend = None
    if config.DEVICE == "vlq":
        use_simulator()


def register_hpc(device: str, hpc_device: HPCDevice) -> None:
    """Store a loaded LUMI device layout; replaces the active one if that device is in use."""
    global backend
    _hpc_backends[device] = hpc_device
    if config.DEVICE == device:
        backend = hpc_device


def has_hpc(device: str) -> bool:
    return device in _hpc_backends


def use_hpc(device: str) -> None:
    global backend
    backend = _hpc_backends[device]
    config.DEVICE = device
    state.mark_activity()
    logger.info(f"Using LUMI device {device}")


def clear_hpc() -> None:
    """Forget the LUMI devices and fall back to the simulator if one was active."""
    _hpc_backends.clear()
    if config.DEVICE in HPC_DEVICES:
        use_simulator()


def get_backend():
    """Return the current backend instance (may be simulator)."""
    if backend is None:
        # Lazy init if not initialized explicitly
        init_backend()
    return backend


def set_device(device: str) -> dict:
    """
    Switch backend device. Returns a dict describing the result.
    """
    if device == "simulator":
        use_simulator()
    elif device == "vlq":
        if _vlq_backend is None:
            return {"device": config.DEVICE, "error": "Authenticate VLQ first"}
        use_vlq(_vlq_backend)
    elif device in HPC_DEVICES:
        if device not in _hpc_backends:
            return {"device": config.DEVICE, "error": f"{device} layout not loaded"}
        use_hpc(device)
    else:
        return {"device": config.DEVICE, "error": f"Unknown device '{device}'"}

    return {"device": config.DEVICE}


def transpile_for_backend(circuit, layout):
    """Transpile a circuit for the current backend with the given initial layout.

    qaas backends provide their own transpile, which handles the VLQ star
    topology (MOVE routing through the resonator).
    """
    b = get_backend()
    if isinstance(b, HPCDevice):
        return transpile(circuit, target=b.target, initial_layout=layout)
    if hasattr(b, "transpile"):
        return b.transpile(circuit, initial_layout=layout)
    return transpile(circuit, backend=b, initial_layout=layout)


# Qubit mapping helpers


class QubitMappingError(ValueError):
    pass


def max_user_qubit() -> int:
    """Return max user-visible qubit index (integer). Raises QubitMappingError if backend can't provide it."""
    b = get_backend()
    try:
        qubits = b.architecture.qubits
        # qubit names like "QB1", "QB2" -> take numeric part
        return max(int(name[2:]) for name in qubits)
    except Exception:
        logger.exception("Failed to determine max qubit")
        raise QubitMappingError("Backend does not expose architecture.qubits")


def map_user_qubits(q1: int, q2: int) -> tuple[int, int]:
    """
    Map user-visible 1-based qubit numbers (q1, q2) to backend internal indices.
    Raises QubitMappingError with readable message on invalid input.
    """
    if q1 <= 0 or q2 <= 0:
        raise QubitMappingError("Qubit indices must be positive integers")

    b = get_backend()
    try:
        max_q = max_user_qubit()
    except QubitMappingError:
        raise

    if q1 > max_q or q2 > max_q:
        raise QubitMappingError(f"Qubit indices must be <= {max_q}")

    try:
        idx1 = b._qb_to_idx[f"QB{q1}"]
    except Exception:
        raise QubitMappingError(f"Qubit {q1} is offline or unavailable")

    try:
        idx2 = b._qb_to_idx[f"QB{q2}"]
    except Exception:
        raise QubitMappingError(f"Qubit {q2} is offline or unavailable")

    return idx1, idx2

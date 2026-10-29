import logging

from iqm.qiskit_iqm import IQMFakeAphrodite
from qiskit import transpile

from src import config, state

logger = logging.getLogger(__name__)

# Module-level state
backend = None  # will hold a qaas QBackendIQM (VLQ) or IQMFakeAphrodite instance
_simulator = None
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
    else:
        return {"device": config.DEVICE, "error": f"Unknown device '{device}'"}

    return {"device": config.DEVICE}


def transpile_for_backend(circuit, layout):
    """Transpile a circuit for the current backend with the given initial layout.

    qaas backends provide their own transpile, which handles the VLQ star
    topology (MOVE routing through the resonator).
    """
    b = get_backend()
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

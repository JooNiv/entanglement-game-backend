import logging

# iqm-pulla (a qaas dependency) calls logging.config.dictConfig on import, which sets the
# root logger to WARNING and disables all existing loggers. Import it before configuring
# logging so the setup below wins, instead of it silently happening on the first VLQ login.
import iqm.pulla.pulla  # noqa: F401

handler = logging.StreamHandler()
formatter = logging.Formatter(
    "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    "%Y-%m-%d %H:%M:%S",
)
handler.setFormatter(formatter)

# Re-enable loggers (e.g. uvicorn's) that the iqm-pulla dictConfig disabled
for existing in logging.root.manager.loggerDict.values():
    if isinstance(existing, logging.Logger):
        existing.disabled = False

root = logging.getLogger()
root.handlers = [handler]
root.setLevel(logging.INFO)
root.propagate = False

for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
    lg = logging.getLogger(name)
    lg.handlers = [handler]
    lg.setLevel(logging.INFO)
    lg.propagate = False

# quiet noisy libraries (Qiskit, matplotlib, etc.)
noisy = (
    "qiskit",
    "qiskit.passmanager",
    "qiskit.transpiler",
    "qiskit.transpiler.passes",
    "qiskit.passmanager.base_tasks",
    "qiskit.transpiler.passes.basis",
    "matplotlib",
)
for name in noisy:
    lg = logging.getLogger(name)
    lg.handlers = [handler]
    lg.setLevel(logging.WARNING)
    lg.propagate = False

logger = logging.getLogger(__name__)

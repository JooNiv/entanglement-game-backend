import os

from dotenv import load_dotenv

load_dotenv()

try:
    TEST = bool(int(os.getenv("TEST", "0")))
except Exception:
    TEST = False

DEVICE = os.getenv("DEVICE") or "simulator"

# Defaults for the VLQ authentication form in the admin panel
LEXIS_PROJECT = os.getenv("LEXIS_PROJECT", "")
LEXIS_RESOURCE = os.getenv("LEXIS_RESOURCE", "VLQ-FI")
# qaas waits for its backend init job without a time limit, so we stop waiting after this
VLQ_CONNECT_TIMEOUT_SECONDS = int(os.getenv("VLQ_CONNECT_TIMEOUT_SECONDS", "600"))

# LUMI (Q50, Q20) through FireCREST. The admin pastes a FireCREST token in the admin panel.
FIRECREST_URL = os.getenv("FIRECREST_URL", "https://api.lumi.csc.fi/v1")
FIRECREST_SYSTEM = os.getenv("FIRECREST_SYSTEM", "lumi")
# Optional: pin the FireCREST API version instead of detecting it from the server
FIRECREST_API_VERSION = os.getenv("FIRECREST_API_VERSION", "")
# Default for the Slurm project field in the admin panel, e.g. project_462000xxx
SLURM_ACCOUNT = os.getenv("SLURM_ACCOUNT", "")
SLURM_PARTITION = os.getenv("SLURM_PARTITION", "q_fiqci")
SLURM_TIME = os.getenv("SLURM_TIME", "00:15:00")
# Where jobs run on LUMI; {account} and {user} are filled in on connect
FIRECREST_WORKDIR = os.getenv(
    "FIRECREST_WORKDIR", "/scratch/{account}/{user}/entanglement-game"
)
LUMI_JOB_POLL_SECONDS = float(os.getenv("LUMI_JOB_POLL_SECONDS", "3"))
LUMI_JOB_TIMEOUT_SECONDS = int(os.getenv("LUMI_JOB_TIMEOUT_SECONDS", "1800"))
# Keep job directories on LUMI after successful jobs (failed jobs are always kept)
LUMI_KEEP_JOB_DIRS = os.getenv("LUMI_KEEP_JOB_DIRS", "0") == "1"
# Run game circuits in a long-lived worker job per device (src/lumi_worker.py) instead of one job per batch
LUMI_WORKER = os.getenv("LUMI_WORKER", "1") == "1"
LUMI_WORKER_TIME = os.getenv("LUMI_WORKER_TIME", "02:00:00")
# The worker stops taking batches this long before its time limit, so the last one can finish
LUMI_WORKER_STOP_MARGIN_SECONDS = int(
    os.getenv("LUMI_WORKER_STOP_MARGIN_SECONDS", "300")
)
# Submit the next worker this long before the current one stops, so it has time to get through the queue
LUMI_WORKER_RENEW_SECONDS = int(os.getenv("LUMI_WORKER_RENEW_SECONDS", "900"))
LUMI_WORKER_POLL_SECONDS = float(os.getenv("LUMI_WORKER_POLL_SECONDS", "2"))
# Local cache of the device layouts fetched from LUMI
LAYOUT_CACHE_DIR = os.getenv("LAYOUT_CACHE_DIR", "data")

ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASS", "secret")

SHOTS = int(os.getenv("SHOTS", "1000"))
VLQ_JOB_TIMEOUT_SECONDS = int(os.getenv("VLQ_JOB_TIMEOUT_SECONDS", "600"))
MAX_CONCURRENT_JOBS = int(os.getenv("MAX_CONCURRENT_JOBS", "2"))

# Inactivity: pause the game, then end the VLQ and LUMI sessions (switching to the simulator) when
# no circuits have been submitted for this long. Submissions, device changes and resuming reset the timer.
IDLE_PAUSE_SECONDS = int(os.getenv("IDLE_PAUSE_SECONDS", "1200"))
IDLE_END_SESSION_SECONDS = int(os.getenv("IDLE_END_SESSION_SECONDS", "3600"))
IDLE_CHECK_SECONDS = int(os.getenv("IDLE_CHECK_SECONDS", "30"))

BATCH_INTERVAL_SECONDS = int(os.getenv("BATCH_INTERVAL_SECONDS", "10"))
MAX_LEADERBOARD_SIZE = int(os.getenv("MAX_LEADERBOARD_SIZE", "100"))
TRANSPILER_WORKERS = int(os.getenv("TRANSPILER_WORKERS", "2"))
BATCH_MAX_CIRCUITS = int(os.getenv("BATCH_MAX_CIRCUITS", "100"))

MAX_USERNAME_LENGTH = int(os.getenv("MAX_USERNAME_LENGTH", "32"))
# Submissions per client IP per minute, 0 disables the limit
SUBMIT_RATE_LIMIT_PER_MINUTE = int(os.getenv("SUBMIT_RATE_LIMIT_PER_MINUTE", "120"))
# Number of reverse proxies that append to X-Forwarded-For, 1 on Rahti
TRUSTED_PROXY_HOPS = int(os.getenv("TRUSTED_PROXY_HOPS", "0"))
MAX_ACTIVE_TASKS = int(os.getenv("MAX_ACTIVE_TASKS", "1000"))
TASK_RESULT_TTL_SECONDS = int(os.getenv("TASK_RESULT_TTL_SECONDS", "600"))
CLEANUP_INTERVAL_SECONDS = int(os.getenv("CLEANUP_INTERVAL_SECONDS", "60"))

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

ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASS", "secret")

SHOTS = int(os.getenv("SHOTS", "1000"))
VLQ_JOB_TIMEOUT_SECONDS = int(os.getenv("VLQ_JOB_TIMEOUT_SECONDS", "600"))
MAX_CONCURRENT_JOBS = int(os.getenv("MAX_CONCURRENT_JOBS", "2"))

# Inactivity: pause the game, then end the VLQ session (switching to the simulator) when no
# circuits have been submitted for this long. Submissions, device changes and resuming reset the timer.
IDLE_PAUSE_SECONDS = int(os.getenv("IDLE_PAUSE_SECONDS", "1200"))
IDLE_END_VLQ_SECONDS = int(os.getenv("IDLE_END_VLQ_SECONDS", "3600"))
IDLE_CHECK_SECONDS = int(os.getenv("IDLE_CHECK_SECONDS", "30"))

BATCH_INTERVAL_SECONDS = int(os.getenv("BATCH_INTERVAL_SECONDS", "10"))
MAX_LEADERBOARD_SIZE = int(os.getenv("MAX_LEADERBOARD_SIZE", "100"))
TRANSPILER_WORKERS = int(os.getenv("TRANSPILER_WORKERS", "2"))
BATCH_MAX_CIRCUITS = int(os.getenv("BATCH_MAX_CIRCUITS", "100"))

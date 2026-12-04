# CSC ACF Quantum Demo

Backend for a Quantum entanglement demo game for CSC ACF conference 2025

# Running locally

## Set environment variables

Create a `.env` file in `/backend` and add your variables accroding to `backend/.example-env`

## Docker

```bash
docker compose up --build
```

## UV

### Install backend depenencies

Recommended way to install python dependencies is via uv.
Uv can be installed by running:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

With uv one can install dependencies with:

```bash
uv sync #or 'uv sync --no-dev' for no dev dependencies
```

`py4lexis` is installed from IT4I's package index (configured in `pyproject.toml`) and depends on a git URL, so `git` must be available.

### Running manually

```bash
uv run fastapi run src/main.py --host 0.0.0.0 --port 8000
```

### Tests

```bash
uv run pytest
```

# Quantum backends

The backend starts on a local simulator (`IQMFakeAphrodite`). Real runs go to the IT4I VLQ quantum computer through IT4I's Quantum-as-a-Service client (`qaas`), authenticated with LEXIS (`py4lexis`):

1. In the admin panel, select VLQ, enter the LEXIS project and resource (e.g. `VLQ-FI`) and click Authenticate.
2. The panel shows a MyAccessID login link. Open it and log in within about 2 minutes.
3. The backend connects to VLQ (this can take a few minutes) and switches to it. If connecting takes longer than `VLQ_CONNECT_TIMEOUT_SECONDS` (default 10 min) the attempt is marked failed and can be retried; an attempt in progress can also be cancelled from the panel. Set `QPROVIDER_LOGLEVEL=DEBUG` to see the state of qaas's HEAppE jobs in the logs.

The session is kept in memory only, so a restart requires a new login. The session lasts as long as the access token the VLQ backend was built with (it is treated as expired 5 minutes early so running jobs can finish); after that, submissions are rejected with 503 until the admin authenticates again.

## Q50 and Q20 on LUMI

VTT Q50 and Aalto Q20 are reached through LUMI's FireCREST API (`pyfirecrest`). Jobs run in the `q_fiqci` partition.

1. Get a FireCREST access token from MyCSC (https://my.csc.fi/firecrest-token, valid 24 h).
2. In the admin panel, paste the token, enter the Slurm project (e.g. `project_462000xxx`) and click Connect. The backend checks the token, creates the work dir (`FIRECREST_WORKDIR`, default `/scratch/<project>/<user>/entanglement-game`) and uploads `remote/bell_runner.py` there.
3. Select Q50 or Q20. The first time, the backend runs a short Slurm job that fetches the device's qubit layout; it is cached in `LAYOUT_CACHE_DIR` and can be refreshed from the panel.

Selecting a device also starts its worker: a Slurm job (`LUMI_WORKER_TIME`, default 2 h) that runs `bell_runner.py serve`, loading the `fiqci-vtt-qiskit` module and the IQM backend once. Each batch of games is uploaded to the worker's inbox on LUMI (`<work dir>/workers/<device>-<id>/`); the worker runs all waiting batches in one IQM job and writes the counts to its outbox, which the backend polls through FireCREST. Only the qubit numbers are sent; the runner builds and transpiles the Bell circuits itself. While the device is in use, the next worker is submitted `LUMI_WORKER_RENEW_SECONDS` (default 15 min) before the current one stops, so the handover doesn't wait for the queue. Logging out (also after inactivity) cancels the workers. If a worker fails, its batches fail with its `stderr.log` and the next batch starts a new one; the worker directory is then kept for debugging.

With `LUMI_WORKER=0` each batch is instead its own Slurm job that writes `result.json`. Job directories are removed after successful jobs and kept after failed ones for debugging.

The token is kept in memory only. When it expires (5 minutes before its real expiry), submissions are rejected with 503 until a new token is pasted.

## Inactivity

If no circuits are submitted for `IDLE_PAUSE_SECONDS` (default 20 min) the game is paused. After `IDLE_END_SESSION_SECONDS` (default 1 h) the VLQ and LUMI sessions are also ended, which switches the backend to the simulator. Submissions, device changes and resuming the game reset the timer.

## Abuse limits

`/submit` accepts at most `SUBMIT_RATE_LIMIT_PER_MINUTE` circuits per client IP per minute (default 120, 0 turns it off) and answers 429 above that. Players on the same network, such as venue Wi-Fi, share one IP, so keep the limit generous for events. Behind a reverse proxy the backend only sees the proxy's IP, so set `TRUSTED_PROXY_HOPS` to the number of proxies in front of it (1 on Rahti). The client IP is then taken from that position counted from the end of `X-Forwarded-For`, which the proxies append to; entries further left come from the client and can be faked. Don't use uvicorn's `FORWARDED_ALLOW_IPS="*"` for this: it takes the leftmost entry. On Rahti this relies on the route keeping the default forwarded header policy (Append).

At most `MAX_ACTIVE_TASKS` circuits (default 1000) can be waiting or running at once; further submissions get 503. Usernames must be at most `MAX_USERNAME_LENGTH` characters (default 32). Results and circuit images of finished circuits are dropped after `TASK_RESULT_TTL_SECONDS` (default 10 min).
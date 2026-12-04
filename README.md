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

### Running manually

```bash
uv run fastapi run src/main.py --host 0.0.0.0 --port 8000
```

### Tests

```bash
uv run pytest
```

# Quantum backends

The backend starts on a local simulator (`IQMFakeAphrodite`). Real runs go to Q50 and Q20 on LUMI.

## Q50 and Q20 on LUMI

VTT Q50 and Aalto Q20 are reached through LUMI's FireCREST API (`pyfirecrest`). Jobs run in the Slurm partition chosen when connecting, `q_fiqci` (default, `SLURM_PARTITION`) or `small`. Changing the partition means reconnecting; this stops the workers running in the old partition.

1. Get a FireCREST access token from MyCSC (https://my.csc.fi/firecrest-token, valid 24 h).
2. In the admin panel, paste the token, enter the Slurm project (e.g. `project_462000xxx`) and click Connect. The backend checks the token, creates the work dir (`FIRECREST_WORKDIR`, default `/scratch/<project>/<user>/entanglement-game`) and uploads `remote/bell_runner.py` there.
3. Select Q50 or Q20. The first time, the backend runs a short Slurm job that fetches the device's qubit layout; it is cached in `LAYOUT_CACHE_DIR` and can be refreshed from the panel.

Selecting a device also starts its worker: a Slurm job (`LUMI_WORKER_TIME`, default 2 h) that runs `bell_runner.py serve`, loading the `fiqci-vtt-qiskit` module and the IQM backend once. Each batch of games is uploaded to the worker's inbox on LUMI (`<work dir>/workers/<device>-<id>/`); the worker runs all waiting batches in one IQM job and writes the counts to its outbox, which the backend polls through FireCREST. Only the qubit numbers are sent; the runner builds and transpiles the Bell circuits itself. While the device is in use, the next worker is submitted `LUMI_WORKER_RENEW_SECONDS` (default 15 min) before the current one stops, so the handover doesn't wait for the queue. Logging out (also after inactivity) cancels the workers. If a worker fails, its batches fail with its `stderr.log` and the next batch starts a new one; the worker directory is then kept for debugging.

With `LUMI_WORKER=0` each batch is instead its own Slurm job that writes `result.json`. Job directories are removed after successful jobs and kept after failed ones for debugging.

The token is kept in memory only. When it expires (5 minutes before its real expiry), submissions are rejected with 503 until a new token is pasted.

## Inactivity

If no circuits are submitted for `IDLE_PAUSE_SECONDS` (default 20 min) the game is paused. After `IDLE_END_SESSION_SECONDS` (default 1 h) the LUMI session is also ended, which switches the backend to the simulator. Submissions, device changes and resuming the game reset the timer.

## Abuse limits

`/submit` accepts at most `SUBMIT_RATE_LIMIT_PER_MINUTE` circuits per client IP per minute (default 120, 0 turns it off) and answers 429 above that. Players on the same network, such as venue Wi-Fi, share one IP, so keep the limit generous for events. Behind a reverse proxy the backend only sees the proxy's IP, so set `TRUSTED_PROXY_HOPS` to the number of proxies in front of it (1 on Rahti). The client IP is then taken from that position counted from the end of `X-Forwarded-For`, which the proxies append to; entries further left come from the client and can be faked. Don't use uvicorn's `FORWARDED_ALLOW_IPS="*"` for this: it takes the leftmost entry. On Rahti this relies on the route keeping the default forwarded header policy (Append).

At most `MAX_ACTIVE_TASKS` circuits (default 1000) can be waiting or running at once; further submissions get 503. Usernames must be at most `MAX_USERNAME_LENGTH` characters (default 32). Results and circuit images of finished circuits are dropped after `TASK_RESULT_TTL_SECONDS` (default 10 min).
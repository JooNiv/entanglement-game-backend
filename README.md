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

## Inactivity

If no circuits are submitted for `IDLE_PAUSE_SECONDS` (default 20 min) the game is paused. After `IDLE_END_VLQ_SECONDS` (default 1 h) the VLQ session is also ended, which switches the backend to the simulator. Submissions, device changes and resuming the game reset the timer.
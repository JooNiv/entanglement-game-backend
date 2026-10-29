FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.11.19 /uv /uvx /bin/

# py4lexis depends on a package installed from a git URL
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*

# ensure uv can write its cache dir
RUN mkdir -p /.cache/uv && chmod 0777 /.cache/uv

# Copy the project into the image
COPY . /app

# Sync the project into a new environment, asserting the lockfile is up to date
WORKDIR /app

ARG DEVICE="simulator"
ENV DEVICE=${DEVICE}

RUN uv sync --locked --no-dev

RUN chmod -R a+rX /app && chmod -R a+rwX /app/.venv || true

EXPOSE 8000

# Default command runs fastapi pointing at main.py
CMD ["uv", "run", "--no-sync", "fastapi", "run", "src/main.py", "--host", "0.0.0.0", "--port", "8000"]

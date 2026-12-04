FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.11.19 /uv /uvx /bin/

WORKDIR /app
COPY . /app

ARG DEVICE="simulator"
ENV DEVICE=${DEVICE}

# Sync the project into a new environment, asserting the lockfile is up to date
RUN uv sync --locked --no-dev --no-cache

# OpenShift runs the container as a random user in group 0, so the group gets the owner's rights
RUN mkdir -p /app/data && chgrp -R 0 /app && chmod -R g=u /app

ENV PYTHONUNBUFFERED=1 \
    MPLCONFIGDIR=/tmp/matplotlib
USER 1001

EXPOSE 8000

CMD ["/app/.venv/bin/fastapi", "run", "src/main.py", "--host", "0.0.0.0", "--port", "8000"]

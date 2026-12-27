# syntax=docker/dockerfile:1.7
#
# Trading-system ops image.
#
# Build from the repository root (the build context must contain pyproject.toml):
#   docker build -f deploy/docker/Dockerfile -t trading-system:latest .
#   docker build -f deploy/docker/Dockerfile --build-arg EXTRAS=keyring,dashboard -t trading-system-dashboard:latest .
#
# Build-context filtering lives in deploy/docker/Dockerfile.dockerignore (BuildKit picks up
# "<Dockerfile>.dockerignore" next to the Dockerfile). No secrets are copied or baked in:
# provide them at runtime via env_file / environment variables.

ARG PYTHON_VERSION=3.12

# --------------------------------------------------------------------------- builder
FROM python:${PYTHON_VERSION}-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_ROOT_USER_ACTION=ignore \
    PYTHONDONTWRITEBYTECODE=1

RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH

WORKDIR /src
COPY pyproject.toml README.md LICENSE requirements.lock ./
COPY trading_system ./trading_system

# Comma-separated optional extras from pyproject.toml (keyring, dashboard, ...). Versions are pinned by the
# constraints file requirements.lock (tested versions; extras outside the lock, e.g. dashboard, float).
ARG EXTRAS=keyring
RUN python -m pip install --upgrade pip \
 && python -m pip install -c requirements.lock ".[${EXTRAS}]"

# --------------------------------------------------------------------------- runtime
FROM python:${PYTHON_VERSION}-slim AS runtime

LABEL org.opencontainers.image.title="trading-system" \
      org.opencontainers.image.description="Paper-trading ops layer: scheduler, run-daily, reports, backups"

RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata \
 && rm -rf /var/lib/apt/lists/*

ARG UID=10001
ARG GID=10001
RUN groupadd --system --gid "${GID}" trading \
 && useradd --system --uid "${UID}" --gid trading --home-dir /home/trading \
        --create-home --shell /usr/sbin/nologin trading \
 && mkdir -p /data/var/backups /app \
 && chown -R trading:trading /data

COPY --from=builder /opt/venv /opt/venv
COPY deploy/docker/dashboard_refresh.py /opt/trading-deploy/dashboard_refresh.py

# Source commit shown in /healthz and the page footer: --build-arg TS_RELEASE_SHA=$(git rev-parse HEAD)
ARG TS_RELEASE_SHA=""
# TZ only affects container-local log timestamps; market schedules use their own
# exchange time zones (Asia/Kolkata, America/New_York) via the tz database.
ENV PATH=/opt/venv/bin:$PATH \
    TS_RELEASE_SHA=${TS_RELEASE_SHA} \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=UTC \
    TS_HOME=/data \
    TS_ENV=paper

WORKDIR /app

# Fail the build early if packaged defaults are missing from the wheel or the CLI is broken.
RUN python -c "import importlib.resources as r; assert r.files('trading_system.ops').joinpath('defaults.toml').is_file(), 'defaults.toml not packaged'" \
 && python -m trading_system --help > /dev/null

USER trading

VOLUME ["/data"]

# The scheduler loop refreshes var/<env>/state/heartbeat.json every poll (default 5 min).
# A single run-daily longer than the max age can flag the container unhealthy until it finishes.
HEALTHCHECK --interval=2m --timeout=30s --start-period=5m --retries=3 \
    CMD ["python", "-m", "trading_system", "health", "--max-age-minutes", "15"]

CMD ["python", "-m", "trading_system", "scheduler"]

# syntax=docker/dockerfile:1.7
#
# Trading Desk — zero-friction, read-only hosted demo image.
#
# Build from the repository root:
#   docker build -f deploy/demo/Dockerfile -t trading-desk-demo:latest .
#   docker run --rm -p 127.0.0.1:8787:8787 trading-desk-demo:latest
#
# Serves strictly read-only synthetic paper-trading data (zero real money,
# zero external network calls, zero write endpoints). Honors $PORT for Render,
# Railway, Fly.io, and similar container platforms.
#
# The image also contains the optional customer-account layer (OIDC sign-in +
# PostgreSQL driver). It stays OFF unless SAAS_ENABLED=1 and every SAAS_* setting
# is configured (docs/accounts.md); the default guest demo is unchanged. For a
# slimmer guest-only image: --build-arg EXTRAS=ui

ARG PYTHON_VERSION=3.12
ARG EXTRAS=ui,saas,postgres

# --------------------------------------------------------------------------- builder
FROM python:${PYTHON_VERSION}-slim AS builder
ARG EXTRAS

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_ROOT_USER_ACTION=ignore \
    PYTHONDONTWRITEBYTECODE=1

RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH

WORKDIR /src
COPY pyproject.toml README.md LICENSE requirements.lock ./
COPY trading_system ./trading_system

RUN python -m pip install --upgrade pip \
 && python -m pip install -c requirements.lock ".[${EXTRAS}]"

# --------------------------------------------------------------------------- runtime
FROM python:${PYTHON_VERSION}-slim AS runtime

LABEL org.opencontainers.image.title="trading-desk-demo" \
      org.opencontainers.image.description="Trading Desk read-only interactive synthetic paper-trading demo" \
      org.opencontainers.image.licenses="MIT"

RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata \
 && rm -rf /var/lib/apt/lists/*

ARG UID=10001
ARG GID=10001
RUN groupadd --system --gid "${GID}" trading \
 && useradd --system --uid "${UID}" --gid trading --home-dir /home/trading \
        --create-home --shell /usr/sbin/nologin trading \
 && mkdir -p /demo /app \
 && chown -R trading:trading /demo /app

COPY --from=builder /opt/venv /opt/venv

# Source commit shown in /healthz and the page footer: --build-arg TS_RELEASE_SHA=$(git rev-parse HEAD)
ARG TS_RELEASE_SHA=""
ENV PATH=/opt/venv/bin:$PATH \
    TS_RELEASE_SHA=${TS_RELEASE_SHA} \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=UTC \
    TS_DEMO_PUBLIC=1 \
    PORT=8787

WORKDIR /app

# Pre-seed deterministic offline synthetic demo state into /demo at build time.
USER trading
RUN python -c "from pathlib import Path; from trading_system.ui.demo_seed import seed_demo_state; p = seed_demo_state(Path('/demo')); assert p.seeded"

EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-m", "trading_system.ui.healthcheck"]

CMD ["python", "-m", "trading_system", "demo", "--dir", "/demo", "--public-demo", "--no-browser"]

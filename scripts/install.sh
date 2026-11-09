#!/usr/bin/env bash
# One-command install for Linux: venv + dependencies + config check + the 15-minute tick timer.
#
# Usage: scripts/install.sh [--env paper|sandbox|backtest] [--no-dev] [--system] [--no-timer]
#                           [--skip-smoke-test] [--python PYTHON]
#
#   default    per-user systemd units (~/.config/systemd/user/trading-system-tick.{service,timer});
#              no root needed. Runs while you are logged in; `loginctl enable-linger $USER` (once,
#              may need sudo) keeps it running without a login session.
#   --system   system-wide hardened units via deploy/systemd/install.sh (run with sudo; service user
#              'trading', app dir = this checkout, /etc/trading-system/env for secrets).
#
# After this, nothing is changed or run by hand: every 15 minutes (and after boot/resume) one
# idempotent `python -m trading_system scheduler --once` runs whatever is due (India 19:00 IST,
# U.S. 09:00 IST, DST automatic), catches up after sleep, never double-submits, and runs the
# maintenance jobs (missed-run alerts, backups with rotation, disk space, data refresh, heartbeat).
# The environment is paper by default; this installer cannot select live and never enables it.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
ENV_NAME="paper"
EXTRA=".[dev]"
SYSTEM=0
TIMER=1
SMOKE=1
BASE_PYTHON=""

usage() { awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "${BASH_SOURCE[0]}"; }
log() { printf '==> %s\n' "$*"; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --env)             ENV_NAME="${2:?--env needs a value}"; shift 2 ;;
        --no-dev)          EXTRA=".[keyring]"; shift ;;
        --system)          SYSTEM=1; shift ;;
        --no-timer)        TIMER=0; shift ;;
        --skip-smoke-test) SMOKE=0; shift ;;
        --python)          BASE_PYTHON="${2:?--python needs a value}"; shift 2 ;;
        -h|--help)         usage; exit 0 ;;
        *)                 echo "unknown argument: $1" >&2; usage >&2; exit 64 ;;
    esac
done
case "$ENV_NAME" in paper|sandbox|backtest) ;; *) echo "--env must be paper, sandbox or backtest" >&2; exit 64 ;; esac

cd "$REPO"
VENV_PY="$REPO/.venv/bin/python"

# --- 1. venv -------------------------------------------------------------------------------
if [[ ! -x "$VENV_PY" ]]; then
    if [[ -z "$BASE_PYTHON" ]]; then
        for c in python3.13 python3.12 python3; do
            if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 12))'; then
                BASE_PYTHON="$c"; break
            fi
        done
    fi
    [[ -n "$BASE_PYTHON" ]] || { echo "Python >= 3.12 not found; pass --python PATH" >&2; exit 1; }
    log "creating .venv with $BASE_PYTHON"
    "$BASE_PYTHON" -m venv "$REPO/.venv"
else
    log "using existing virtual environment $VENV_PY"
fi

# --- 2. dependencies -----------------------------------------------------------------------
[[ -f "$REPO/requirements.lock" ]] || { echo "$REPO/requirements.lock not found (pinned, tested versions)" >&2; exit 1; }
log "pip install -c requirements.lock -e \"$EXTRA\""
"$VENV_PY" -m pip install --disable-pip-version-check --quiet --upgrade pip
"$VENV_PY" -m pip install --disable-pip-version-check --quiet -c "$REPO/requirements.lock" -e "$EXTRA"

# --- 3./4. config + directories ----------------------------------------------------------------
export TS_ENV="$ENV_NAME"
export TS_HOME="${TS_HOME:-$REPO}"
log "validating configuration (env=$ENV_NAME)"
"$VENV_PY" -m trading_system --env "$ENV_NAME" config validate
"$VENV_PY" -c "from trading_system.ops.config import ensure_dirs, load_settings; ensure_dirs(load_settings('$ENV_NAME'))"

# --- 5. timer ------------------------------------------------------------------------------------
if (( SYSTEM )); then
    log "installing system-wide units (deploy/systemd/install.sh --mode tick)"
    deploy/systemd/install.sh --mode tick --app-dir "$REPO"
elif (( TIMER )); then
    command -v systemctl >/dev/null 2>&1 || { echo "systemctl not found; use --no-timer and run 'scheduler' (docker compose) instead" >&2; exit 1; }
    UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    mkdir -p "$UNIT_DIR"
    log "installing per-user units into $UNIT_DIR"
    cat > "$UNIT_DIR/trading-system-tick.service" <<EOF
[Unit]
Description=Trading system: scheduler tick (due market runs + maintenance jobs)
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory=$REPO
Environment=TS_ENV=$ENV_NAME
Environment=TS_HOME=$TS_HOME
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=-$REPO/.env
ExecStart=$VENV_PY -m trading_system --env $ENV_NAME scheduler --once
TimeoutStartSec=2h
EOF
    cat > "$UNIT_DIR/trading-system-tick.timer" <<'EOF'
[Unit]
Description=Trading system: scheduler tick every 15 minutes (and after boot/resume)

[Timer]
OnBootSec=2min
OnCalendar=*:0/15
Persistent=true
AccuracySec=30s
Unit=trading-system-tick.service

[Install]
WantedBy=timers.target
EOF
    systemctl --user daemon-reload
    systemctl --user enable --now trading-system-tick.timer
    if command -v loginctl >/dev/null 2>&1 && [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null || true)" != "yes" ]]; then
        echo "note: run 'loginctl enable-linger $USER' once so ticks also run while you are logged out" >&2
    fi
fi

# --- 6. smoke test ------------------------------------------------------------------------------
if (( SMOKE )); then
    log "smoke test: one scheduler tick"
    "$VENV_PY" -m trading_system --env "$ENV_NAME" scheduler --once
fi
log "status"
"$VENV_PY" -m trading_system --env "$ENV_NAME" status
log "installed ($ENV_NAME). Nothing else to do: the tick runs every 15 minutes."

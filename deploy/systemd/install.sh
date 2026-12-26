#!/usr/bin/env bash
# Install the trading-system systemd units.
#
# Usage: sudo deploy/systemd/install.sh [--dry-run] [--mode tick|scheduler] [--app-dir DIR]
#                                       [--user NAME] [--skip-validate] [--no-start]
#
#   --mode tick       (default) trading-system-tick.timer runs `scheduler --once` every 15 min and
#                     after boot/resume; each tick runs whatever is due (markets + maintenance jobs)
#   --mode scheduler  long-running trading-system-scheduler.service instead of the tick timer
#                     (use either, never both). Backups are a maintenance job in both modes.
#   Legacy units from older versions (trading-system-{in,us,backup}.{service,timer}) are disabled
#   and removed. The environment stays TS_ENV=paper unless you change /etc/trading-system/env;
#   this script never enables live trading.
#   --app-dir         repository checkout with .venv (default /opt/paper-trading-demo); unit
#                     paths are rewritten when it differs
#   --dry-run         print every action without changing the system
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
DEFAULT_APP_DIR="/opt/paper-trading-demo"
APP_DIR="$DEFAULT_APP_DIR"
RUN_USER="trading"
MODE="tick"
DRY_RUN=0
VALIDATE=1
START=1
UNIT_DIR="/etc/systemd/system"
CONF_DIR="/etc/trading-system"
UNITS=(
    trading-system-tick.service trading-system-tick.timer
    trading-system-scheduler.service
)
LEGACY_UNITS=(
    trading-system-in.timer trading-system-in.service
    trading-system-us.timer trading-system-us.service
    trading-system-backup.timer trading-system-backup.service
)

usage() { awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "${BASH_SOURCE[0]}"; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run)       DRY_RUN=1; shift ;;
        --mode)          MODE="${2:?--mode needs a value}"; shift 2 ;;
        --app-dir)       APP_DIR="${2:?--app-dir needs a value}"; shift 2 ;;
        --user)          RUN_USER="${2:?--user needs a value}"; shift 2 ;;
        --skip-validate) VALIDATE=0; shift ;;
        --no-start)      START=0; shift ;;
        -h|--help)       usage; exit 0 ;;
        *)               echo "unknown argument: $1" >&2; usage >&2; exit 64 ;;
    esac
done

[[ "$MODE" == timers ]] && MODE=tick  # pre-tick name
case "$MODE" in tick|scheduler) ;; *) echo "--mode must be 'tick' or 'scheduler'" >&2; exit 64 ;; esac
[[ "$APP_DIR" == /* ]] || { echo "--app-dir must be an absolute path" >&2; exit 64; }
APP_DIR="${APP_DIR%/}"
[[ "$RUN_USER" =~ ^[a-z_][a-z0-9_-]*$ ]] || { echo "invalid --user" >&2; exit 64; }
PYTHON="$APP_DIR/.venv/bin/python"

log() { printf '==> %s\n' "$*"; }

run() {
    if (( DRY_RUN )); then
        printf '[dry-run] '; printf '%q ' "$@"; printf '\n'
    else
        "$@"
    fi
}

if (( ! DRY_RUN )) && [[ $EUID -ne 0 ]]; then
    echo "must run as root (or use --dry-run)" >&2
    exit 1
fi
if ! command -v systemctl >/dev/null 2>&1; then
    if (( DRY_RUN )); then echo "warning: systemctl not found; showing actions only" >&2
    else echo "systemctl not found; this host does not run systemd" >&2; exit 1; fi
fi

if [[ ! -x "$PYTHON" ]]; then
    msg="python venv not found at $PYTHON (create it: python3.12 -m venv $APP_DIR/.venv && $APP_DIR/.venv/bin/pip install -c $APP_DIR/requirements.lock '$APP_DIR[keyring]')"
    if (( DRY_RUN )); then echo "warning: $msg" >&2; else echo "$msg" >&2; exit 1; fi
fi

# --- service account ------------------------------------------------------------------
if ! id -u "$RUN_USER" >/dev/null 2>&1; then
    log "creating system user $RUN_USER"
    run useradd --system --user-group --home-dir /nonexistent --no-create-home \
        --shell /usr/sbin/nologin "$RUN_USER"
fi

# --- state directory (the only writable path for the units) ------------------------------
log "preparing $APP_DIR/var"
run install -d -m 0750 -o "$RUN_USER" -g "$RUN_USER" "$APP_DIR/var"
run chown -R "$RUN_USER:$RUN_USER" "$APP_DIR/var"

# --- secrets / overrides file ------------------------------------------------------------
log "preparing $CONF_DIR"
run install -d -m 0750 -o root -g "$RUN_USER" "$CONF_DIR"
if [[ ! -e "$CONF_DIR/env" ]]; then
    run install -m 0640 -o root -g "$RUN_USER" "$REPO_DIR/.env.example" "$CONF_DIR/env"
    log "created $CONF_DIR/env from template: edit it to add secrets"
else
    log "$CONF_DIR/env exists; leaving it unchanged"
fi

# --- legacy per-market units ------------------------------------------------------------------
for unit in "${LEGACY_UNITS[@]}"; do
    if [[ -e "$UNIT_DIR/$unit" ]]; then
        log "removing legacy unit $unit"
        run systemctl disable --now "$unit" || true
        run rm -f "$UNIT_DIR/$unit"
    fi
done

# --- unit files ----------------------------------------------------------------------------
log "installing units into $UNIT_DIR"
for unit in "${UNITS[@]}"; do
    src="$SCRIPT_DIR/$unit"
    dst="$UNIT_DIR/$unit"
    [[ -f "$src" ]] || { echo "missing unit file: $src" >&2; exit 1; }
    if (( DRY_RUN )); then
        echo "[dry-run] render $src -> $dst (app dir $APP_DIR, user $RUN_USER)"
        continue
    fi
    tmp="$(mktemp "$UNIT_DIR/.${unit}.XXXXXX")"
    sed -e "s#$DEFAULT_APP_DIR#$APP_DIR#g" \
        -e "s#^User=trading\$#User=$RUN_USER#" \
        -e "s#^Group=trading\$#Group=$RUN_USER#" \
        -e 's/\r$//' "$src" > "$tmp"
    chmod 0644 "$tmp"
    mv -f "$tmp" "$dst"
done

if command -v systemd-analyze >/dev/null 2>&1; then
    (( DRY_RUN )) || systemd-analyze verify "${UNITS[@]/#/$UNIT_DIR/}" || echo "warning: systemd-analyze reported issues" >&2
fi
run systemctl daemon-reload

# --- configuration check as the service user ------------------------------------------------
if (( VALIDATE )); then
    log "validating configuration as $RUN_USER"
    run systemd-run --quiet --wait --pipe --collect \
        -p User="$RUN_USER" -p WorkingDirectory="$APP_DIR" \
        -p EnvironmentFile=-"$CONF_DIR/env" -E TS_HOME="$APP_DIR" \
        "$PYTHON" -m trading_system config validate
fi

# --- enable ----------------------------------------------------------------------------------
if (( START )); then
    now=(--now)
else
    now=()
fi
if [[ "$MODE" == tick ]]; then
    log "mode: tick (scheduler service disabled)"
    run systemctl disable --now trading-system-scheduler.service || true
    run systemctl enable ${now[@]+"${now[@]}"} trading-system-tick.timer
else
    log "mode: scheduler (tick timer disabled)"
    run systemctl disable --now trading-system-tick.timer || true
    run systemctl enable ${now[@]+"${now[@]}"} trading-system-scheduler.service
fi

if (( ! DRY_RUN )); then
    systemctl list-timers --all 'trading-system-*' --no-pager || true
fi
log "done. Check: python -m trading_system status; systemctl list-timers 'trading-system-*'; journalctl -u trading-system-tick.service"

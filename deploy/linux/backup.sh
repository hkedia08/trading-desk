#!/usr/bin/env bash
# Back up trading-system state: `python -m trading_system backup` with retention.
#
# Usage: deploy/linux/backup.sh [--keep-last N] [--max-age-days N] [--env ENV] [--env-file FILE]
# Without retention flags the [backup] section of the config applies (keep_last=14, max_age_days=90).
# Archives land in $TS_HOME/var/backups; ship them off-host (rsync/rclone) after this runs.
#
# Overridable via environment: TS_APP_DIR (repo root), TS_PYTHON (interpreter), TS_HOME, TS_ENV.
# Cron example (cronie; CRON_TZ on its own line):
#   CRON_TZ=Asia/Kolkata
#   0 6 * * * /opt/paper-trading-demo/deploy/linux/backup.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${TS_APP_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
PYTHON="${TS_PYTHON:-$APP_DIR/.venv/bin/python}"
ENV_FILE="/etc/trading-system/env"
KEEP_LAST=""
MAX_AGE_DAYS=""
TS_ENV_ARG=""

usage() {
    awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "${BASH_SOURCE[0]}"
}

is_uint() { [[ "$1" =~ ^[0-9]+$ ]]; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --keep-last)    KEEP_LAST="${2:?--keep-last needs a value}"; shift 2 ;;
        --max-age-days) MAX_AGE_DAYS="${2:?--max-age-days needs a value}"; shift 2 ;;
        --env)          TS_ENV_ARG="${2:?--env needs a value}"; shift 2 ;;
        --env-file)     ENV_FILE="${2:?--env-file needs a value}"; shift 2 ;;
        -h|--help)      usage; exit 0 ;;
        *)              echo "unknown argument: $1" >&2; usage >&2; exit 64 ;;
    esac
done

if [[ -n "$KEEP_LAST" ]] && ! is_uint "$KEEP_LAST"; then echo "--keep-last must be an integer" >&2; exit 64; fi
if [[ -n "$MAX_AGE_DAYS" ]] && ! is_uint "$MAX_AGE_DAYS"; then echo "--max-age-days must be an integer" >&2; exit 64; fi

# Load KEY=VALUE lines without evaluating them as shell; existing environment wins.
if [[ -r "$ENV_FILE" ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        [[ -z "${line//[[:space:]]/}" || "$line" =~ ^[[:space:]]*# ]] && continue
        line="${line#export }"
        key="${line%%=*}"
        value="${line#*=}"
        key="${key//[[:space:]]/}"
        [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
        if [[ "$value" =~ ^\"(.*)\"$ || "$value" =~ ^\'(.*)\'$ ]]; then value="${BASH_REMATCH[1]}"; fi
        [[ -z "$value" ]] && continue
        if [[ -z "${!key+x}" ]]; then export "$key=$value"; fi
    done < "$ENV_FILE"
fi

export TS_HOME="${TS_HOME:-$APP_DIR}"
export TS_ENV="${TS_ENV_ARG:-${TS_ENV:-paper}}"

if [[ ! -x "$PYTHON" ]]; then
    echo "python interpreter not found or not executable: $PYTHON" >&2
    exit 3
fi

args=(backup)
[[ -n "$KEEP_LAST" ]] && args+=(--keep-last "$KEEP_LAST")
[[ -n "$MAX_AGE_DAYS" ]] && args+=(--max-age-days "$MAX_AGE_DAYS")

cd "$APP_DIR"
exec "$PYTHON" -m trading_system --env "$TS_ENV" "${args[@]}"

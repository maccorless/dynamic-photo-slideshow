#!/bin/bash
# Restart the slideshow if its heartbeat file is stale (frozen or crashed).
# Run every minute from a LaunchAgent (see scripts/install_watchdog.sh).
# The app writes <cache dir>/.photo_slideshow_health.json about every 10 seconds.
set -u
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
CACHE_DIR="${PHOTO_SLIDESHOW_CACHE_DIR:-${PHOTO_SLIDESHOW_BASE_DIR:-$HOME}}"
HEALTH="$CACHE_DIR/.photo_slideshow_health.json"
MAX_AGE="${WATCHDOG_MAX_AGE:-180}"      # seconds without a heartbeat before we act
LOG="${WATCHDOG_LOG:-$HOME/.photo_slideshow_watchdog.log}"
PGREP_PATTERN="${WATCHDOG_PGREP_PATTERN:-main_pygame.py}"
DRY_RUN="${WATCHDOG_DRY_RUN:-}"         # 1 = print OK/RESTART and exit; touch nothing (used by tests)

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG"; }

running_pid="$(pgrep -f "$PGREP_PATTERN" | head -1 || true)"
age=999999
if [ -f "$HEALTH" ]; then
    mtime=$(stat -f %m "$HEALTH")
    age=$(( $(date +%s) - mtime ))
fi

if [ -n "$running_pid" ] && [ "$age" -le "$MAX_AGE" ]; then
    [ "$DRY_RUN" = "1" ] && echo OK
    exit 0      # healthy
fi

if [ "$DRY_RUN" = "1" ]; then
    echo RESTART
    exit 0
fi

# During the sleep schedule the app still writes heartbeats, so a stale file means a real problem.
if [ -n "$running_pid" ]; then
    log "Heartbeat is ${age}s old (limit ${MAX_AGE}s); killing frozen pid $running_pid"
    kill "$running_pid" 2>/dev/null; sleep 3; kill -9 "$running_pid" 2>/dev/null
else
    log "Slideshow not running; starting it"
fi

cd "$APP_DIR" || exit 1
nohup ./launcher.sh >/dev/null 2>&1 &
log "Started (pid $!)"

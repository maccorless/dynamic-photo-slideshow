#!/bin/bash
# App smoke test: launch the slideshow in an ISOLATED config/log dir (your live config and
# log are never touched), with a 5-second slide timer so several slides are exercised.
# Usage: scripts/smoke_app.sh [venv_dir] [seconds] [photo_timer]
set -u
cd "$(dirname "$0")/.."
VENV="${1:-venv}"; SECS="${2:-45}"; TIMER="${3:-5}"
LIVE="$HOME/.photo_slideshow_config.json"
WORK="$(mktemp -d /tmp/slideshow_smoke.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT
python3 - "$LIVE" "$WORK/.photo_slideshow_config.json" "$TIMER" <<'PY'
import json, os, sys
live, out, timer = sys.argv[1], sys.argv[2], int(sys.argv[3])
cfg = json.load(open(live)) if os.path.exists(live) else {}
cfg["PHOTO_TIMER"] = timer
cfg["VIDEO_MAX_TIMER"] = 10   # short videos too, so a clip on the first slide cannot eat the run
cfg["show_countdown_timer"] = True
json.dump(cfg, open(out, "w"), indent=2)
PY
export PHOTO_SLIDESHOW_CONFIG_DIR="$WORK" PHOTO_SLIDESHOW_LOG_DIR="$WORK" PHOTO_SLIDESHOW_CACHE_DIR="$WORK"
# The play log must live in $WORK; remember what (if anything) is in the real home so we can prove it is untouched.
home_played() { stat -f '%N %m %z' "$HOME"/.photo_slideshow_played.db* 2>/dev/null; }
HOME_PLAYED_BEFORE="$(home_played)"
LOG="$WORK/.photo_slideshow.log"
pkill -f main_pygame.py 2>/dev/null; sleep 2
"$VENV/bin/python" main_pygame.py > "$WORK/stdout.txt" 2>&1 &
PID=$!
sleep "$SECS"
fail=0
kill -0 $PID 2>/dev/null || { echo "FAIL: app exited early"; fail=1; }
kill -TERM $PID 2>/dev/null; sleep 4
NEW=$(cat "$LOG" 2>/dev/null)
echo "$NEW" | grep -q "Cache status: [1-9]" || { echo "FAIL: photos not loaded"; fail=1; }
SLIDES=$(echo "$NEW" | sed -n 's/.*Session Summary: \([0-9]*\) slides.*/\1/p' | tail -1)
[ "${SLIDES:-0}" -ge 3 ] || { echo "FAIL: expected >=3 slides with a ${TIMER}s timer, got ${SLIDES:-0}"; fail=1; }
if grep -q "Traceback" "$WORK/stdout.txt" || echo "$NEW" | grep -q "Traceback"; then echo "FAIL: traceback"; fail=1; fi
ERR=$(echo "$NEW" | grep " - ERROR - " | grep -v "voice_command_service")
[ -n "$ERR" ] && { echo "FAIL: errors logged:"; echo "$ERR" | cut -c1-200 | head; fail=1; }
[ "$(home_played)" = "$HOME_PLAYED_BEFORE" ] || { echo "FAIL: ~/.photo_slideshow_played.db* changed during the run (cache dir not isolated)"; fail=1; }
ls "$WORK"/.photo_slideshow_played.db >/dev/null 2>&1 || { echo "FAIL: play log not created in the isolated dir"; fail=1; }
grep -q "implemented in both" "$WORK/stdout.txt" && echo "WARN: duplicate SDL libs"
if [ $fail != 0 ] && [ -z "${SMOKE_RETRIED:-}" ] && echo "$NEW" | grep -q "Failed to display video"; then
  echo "INCONCLUSIVE: run was stopped during video playback; retrying once"
  exec env SMOKE_RETRIED=1 "$0" "$@"
fi
[ $fail = 0 ] && echo "SMOKE PASS (${SLIDES} slides in ${SECS}s at a ${TIMER}s timer; isolated config, live config untouched)"
exit $fail

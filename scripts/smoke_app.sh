#!/bin/bash
# App smoke test: launch the slideshow with the given venv, let it run, require a healthy log.
# Usage: scripts/smoke_app.sh [venv_dir] [seconds]
set -u
cd "$(dirname "$0")/.."
VENV="${1:-venv}"; SECS="${2:-75}"
LOG="$HOME/.photo_slideshow.log"
pkill -f main_pygame.py 2>/dev/null; sleep 2
START=$(wc -l < "$LOG"); INODE=$(stat -f %i "$LOG")
"$VENV/bin/python" main_pygame.py > /tmp/smoke_app.out 2>&1 &
PID=$!
sleep "$SECS"
fail=0
kill -0 $PID 2>/dev/null || { echo "FAIL: app exited early"; fail=1; }
kill -TERM $PID 2>/dev/null; sleep 4
# The log rotates (RotatingFileHandler): if the file was replaced, everything in it is new.
[ "$(stat -f %i "$LOG")" != "$INODE" ] && START=0
NEW=$(tail -n +$((START+1)) "$LOG")
echo "$NEW" | grep -q "Cache status: [1-9]" || { echo "FAIL: photos not loaded"; fail=1; }
echo "$NEW" | grep -q "Session Summary: [1-9][0-9]* slides displayed" || { echo "FAIL: no slide displayed / unclean stop"; fail=1; }
if grep -q "Traceback" /tmp/smoke_app.out || echo "$NEW" | grep -q "Traceback"; then echo "FAIL: traceback"; fail=1; fi
ERR=$(echo "$NEW" | grep " - ERROR - " | grep -v "voice_command_service" )
[ -n "$ERR" ] && { echo "FAIL: errors logged:"; echo "$ERR" | cut -c1-200 | head; fail=1; }
grep -q "implemented in both" /tmp/smoke_app.out && { echo "WARN: duplicate SDL libs"; }
[ $fail = 0 ] && echo "SMOKE PASS ($(echo "$NEW" | grep 'Session Summary' | sed 's/.*Summary: //'))"
exit $fail

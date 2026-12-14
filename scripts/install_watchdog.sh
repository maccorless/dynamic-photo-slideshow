#!/bin/bash
# Write (and optionally load) a LaunchAgent that runs scripts/watchdog.sh every 60 seconds.
#   scripts/install_watchdog.sh           write the plist and print how to load it
#   scripts/install_watchdog.sh --load    also load it now
set -eu
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="com.photoslideshow.watchdog"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>$APP_DIR/scripts/watchdog.sh</string></array>
  <key>StartInterval</key><integer>60</integer>
  <key>RunAtLoad</key><true/>
</dict></plist>
PLISTEOF
echo "Wrote $PLIST"
if [ "${1:-}" = "--load" ]; then
    launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$PLIST"
    echo "Loaded. Remove with: launchctl bootout gui/$(id -u)/$LABEL && rm '$PLIST'"
else
    echo "Load it with: $0 --load"
fi

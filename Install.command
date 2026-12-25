#!/bin/bash
# Double-click to set up this Mac.
cd "$(dirname "$0")" || exit 1
main() {
  set -e
  [ -x .venv/bin/python3 ] || python3 -m venv .venv
  .venv/bin/pip install --quiet rumps Pillow
  # First time only: hooks + start at login. Already set up: just restart the app.
  plist="$HOME/Library/LaunchAgents/com.$(id -un).claudetracker.plist"
  if [ -f "$plist" ]; then
    launchctl unload "$plist" 2>/dev/null || true
    launchctl load "$plist"
  else
    bash install.sh
  fi
  .venv/bin/python3 install_limits.py
}
( main ) || echo "Setup failed. Send a photo of this window."
read -r -p "Press Enter to close."

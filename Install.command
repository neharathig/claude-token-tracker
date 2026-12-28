#!/bin/bash
# Double-click to set up this Mac.
cd "$(dirname "$0")" || exit 1
main() {
  set -e
  [ -x .venv/bin/python3 ] || python3 -m venv .venv
  .venv/bin/pip install --quiet rumps Pillow
  # Already set up (under any account name): just restart it. Otherwise install.
  found=""
  for plist in "$HOME"/Library/LaunchAgents/com.*.claudetracker.plist; do
    if [ -f "$plist" ] && grep -qF "/app.py</string>" "$plist"; then
      found=yes
      launchctl unload "$plist" 2>/dev/null || true
      launchctl load "$plist"
    fi
  done
  [ -n "$found" ] || bash install.sh
  .venv/bin/python3 install_limits.py
}
( main ) || echo "Setup failed. Send a photo of this window."
read -r -p "Press Enter to close."

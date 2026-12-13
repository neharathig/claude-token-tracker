#!/bin/bash
set -e

TRACKER_DIR="/Users/malani/Documents/Claude Token Tracker"
PLIST_LABEL="com.saurav.claudetracker"
PLIST_PATH="$HOME/Library/LaunchAgents/${PLIST_LABEL}.plist"
VENV_DIR="$TRACKER_DIR/.venv"
VENV_PYTHON="$VENV_DIR/bin/python3"
HOOK_CMD="$VENV_PYTHON '$TRACKER_DIR/hook.py'"

echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo " Claude Token Tracker — Installer"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

# 1. Create venv + install rumps
echo ""
echo "📦 Creating venv and installing rumps…"
python3 -m venv "$VENV_DIR"
"$VENV_DIR/bin/pip" install rumps --quiet
echo "   ✓ rumps ready"

# 2. Register Claude Code Stop hook (uses venv python)
echo ""
echo "🔗 Registering Stop hook in ~/.claude/settings.json…"
"$VENV_PYTHON" - "$HOOK_CMD" << 'PYEOF'
import json, os, sys

settings_path = os.path.expanduser("~/.claude/settings.json")
hook_cmd = sys.argv[1]

try:
    with open(settings_path) as f:
        settings = json.load(f)
except Exception:
    settings = {}

hooks     = settings.setdefault("hooks", {})
stop_list = hooks.setdefault("Stop", [])

for entry in stop_list:
    for h in entry.get("hooks", []):
        if h.get("command") == hook_cmd:
            print("   ✓ Hook already registered")
            sys.exit(0)

stop_list.append({
    "matcher": "",
    "hooks": [{"type": "command", "command": hook_cmd, "async": True}]
})

with open(settings_path, "w") as f:
    json.dump(settings, f, indent=2)
print("   ✓ Hook registered (async Stop event)")
PYEOF

# 3. Write LaunchAgent plist
echo ""
echo "🚀 Creating LaunchAgent for auto-start on login…"
cat > "$PLIST_PATH" << PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${PLIST_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>${VENV_PYTHON}</string>
        <string>${TRACKER_DIR}/app.py</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>10</integer>
    <key>StandardOutPath</key>
    <string>/tmp/claude_tracker.log</string>
    <key>StandardErrorPath</key>
    <string>/tmp/claude_tracker_err.log</string>
</dict>
</plist>
PLIST
echo "   ✓ Plist: $PLIST_PATH"

# 4. Load and start
echo ""
echo "▶  Starting the menu bar app…"
launchctl unload "$PLIST_PATH" 2>/dev/null || true
launchctl load   "$PLIST_PATH"
sleep 2
echo "   ✓ Running"

echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo " ✅ Done!"
echo ""
echo "   • Look for 🟢/🟡/🔴 in your menu bar"
echo "   • Settings: http://localhost:8765"
echo "   • Logs:     /tmp/claude_tracker_err.log"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

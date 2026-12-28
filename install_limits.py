#!/usr/bin/env python3
"""
Set up limit enforcement on this device (Mac or Windows). Only adds missing entries to
~/.claude/settings.json; existing hooks and statusLine are left alone.
  python install_limits.py            install
  python install_limits.py --remove   remove the limit hook
"""
import getpass, json, os, shutil, sys, time

import config_store

BASE = os.path.dirname(os.path.abspath(__file__))
SETTINGS = os.path.expanduser("~/.claude/settings.json")
CONFIG = os.path.join(BASE, "config.json")


def command(script):
    venv = os.path.join(BASE, ".venv", "bin", "python3")
    python = venv if os.path.exists(venv) else sys.executable
    return " ".join(f'"{p}"'.replace("\\", "/") for p in (python, os.path.join(BASE, script)))


def has(settings, event, script):
    return any(script in h.get("command", "")
               for entry in settings.get("hooks", {}).get(event, [])
               for h in entry.get("hooks", []))


def main():
    settings = {}
    if os.path.exists(SETTINGS):
        # A file that doesn't parse stops the install rather than being overwritten.
        with open(SETTINGS, encoding="utf-8-sig") as f:
            settings = json.load(f)
        shutil.copy(SETTINGS, f"{SETTINGS}.backup-{int(time.time())}")
    hooks = settings.setdefault("hooks", {})

    if "--remove" in sys.argv:
        for event in ("UserPromptSubmit", "Stop"):
            for entry in hooks.get(event, []):
                entry["hooks"] = [h for h in entry.get("hooks", [])
                                  if "limit_hook.py" not in h.get("command", "")]
            hooks[event] = [e for e in hooks.get(event, []) if e.get("hooks")]
    else:
        config = {}
        if os.path.exists(CONFIG):
            with open(CONFIG, encoding="utf-8-sig") as f:
                config = json.load(f)
        if not config.get("github_pat"):
            token = getpass.getpass("GitHub token (gist scope): ").strip()
            config_store.update(CONFIG, lambda c: c.update(github_pat=token, multi_user=True))
        wanted = [("UserPromptSubmit", "limit_hook.py"), ("Stop", "limit_hook.py"),
                  ("Stop", "hook.py")]  # hook.py feeds the existing graphs
        for event, script in wanted:
            if not has(settings, event, "/" + script):
                hooks.setdefault(event, []).append(
                    {"hooks": [{"type": "command", "command": command(script), "timeout": 30}]})
        for entry in hooks.get("Stop", []):  # reporting after a reply runs in the background
            for h in entry.get("hooks", []):
                if "limit_hook.py" in h.get("command", ""):
                    h["async"] = True
        settings.setdefault("statusLine", {"type": "command", "command": command("statusline_hook.py")})

    os.makedirs(os.path.dirname(SETTINGS), exist_ok=True)
    with open(SETTINGS, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)
    print("Done. Restart Claude Code.")


if __name__ == "__main__":
    main()

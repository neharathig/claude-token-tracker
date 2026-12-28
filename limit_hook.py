#!/usr/bin/env python3
"""
Enforces this device's limit. Register for UserPromptSubmit (warns / blocks) and
Stop (reports usage). Any failure lets the prompt through.
"""
import json, sys, time

import admin_core as core
from limits import DEFAULT_MARGIN, WINDOWS, Device

# Built-in commands that stay usable while blocked. Custom commands send work to Claude.
ALWAYS_ALLOWED = {"/usage", "/status", "/help", "/clear", "/exit", "/quit", "/login", "/logout"}


def evaluate(policy, reports, now):
    """Returns (blocked_messages, warning_messages) for this device."""
    rules = (policy.get("devices") or {}).get(core.HOST)
    if not rules:
        return [], []
    device = Device.from_dict(rules)
    usage  = core.device_usage(reports, now).get(core.HOST, {})
    margin = policy.get("margin", DEFAULT_MARGIN)
    blocked, warnings = [], []
    for window in WINDOWS:
        limit, used = device.limits[window.key], usage.get(window.key, 0)
        state = limit.status(used, margin)
        text = f"{window.label} usage on this device is about {used:.1f}% (limit {limit.percent}%)"
        if state == "blocked":
            blocked.append(text)
        elif state == "warning":
            warnings.append(text)
    return blocked, warnings


def main():
    event = json.load(sys.stdin)
    name = event.get("hook_event_name")
    if not core.token():
        return 0
    data = core.fetch()
    if not data.get("policy"):
        return 0
    core.publish(data)
    words = event.get("prompt", "").split()
    if name != "UserPromptSubmit" or (words and words[0] in ALWAYS_ALLOWED):
        return 0
    blocked, warnings = evaluate(data["policy"], data["reports"], time.time())
    if blocked:
        print("Blocked by your token limit: " + "; ".join(blocked) +
              ". It lifts when the window resets or an admin raises the limit.", file=sys.stderr)
        return 2
    if warnings:
        print(json.dumps({"systemMessage": "Token warning: " + "; ".join(warnings) +
                          ". Save your work now."}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        core.hook.log(f"limits: hook error: {e}")
        sys.exit(0)

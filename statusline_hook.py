#!/usr/bin/env python3
"""
statusLine hook — writes official rate-limit % to rate_state.json ONLY.
Never touches state.json (written by hook.py) — eliminates the race condition
where both scripts read-modify-write the same file simultaneously.
"""
import json, sys, os, tempfile
from datetime import datetime, timezone

import config_store

BASE_DIR   = os.path.dirname(os.path.abspath(__file__))
RATE_FILE  = os.path.join(BASE_DIR, "rate_state.json")   # this script owns this file
import socket as _socket
_HOSTNAME  = _socket.gethostname()
STATE_FILE = os.path.join(BASE_DIR, f"state_{_HOSTNAME}.json")  # read-only here (token windows)
if not os.path.exists(STATE_FILE):
    STATE_FILE = os.path.join(BASE_DIR, "state.json")  # legacy fallback

STALE_AFTER   = 10 * 60  # seconds before an unrefreshed reading is marked stale
MIN_WEEK_PCT  = 2        # below this the weekly % is too coarse to derive limits from

def _log(message):
    """Record a problem in hook_debug.log. Imported late: this runs on every prompt."""
    try:
        import hook
        hook.log(f"statusline: {message}")
    except Exception:
        pass

def _read_json(path):
    """The file's contents, or None if it is missing or unreadable."""
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None

def _write_rate(rate, indent=None):
    """Atomically replace rate_state.json."""
    fd, tmp = tempfile.mkstemp(dir=BASE_DIR, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(rate, f, indent=indent)
        os.replace(tmp, RATE_FILE)
    except Exception as e:
        _log(f"rate_state.json not written: {e}")
        try: os.unlink(tmp)
        except OSError: pass

def mark_stale():
    """
    No rate-limit data in this call: keep existing data and only add a stale flag.
    Preserving official_pct / resets_at prevents a jarring drop to the JSONL fallback.
    The window-expiry guard in app.py discards official_pct once resets_at passes.
    """
    now = datetime.now(timezone.utc)
    try:
        existing = _read_json(RATE_FILE)
        updated_at = existing.get("updated_at")
        if updated_at and (now - datetime.fromisoformat(updated_at)).total_seconds() < STALE_AFTER:
            return  # fresh enough: leave the file untouched
        stale = {**existing, "stale": True, "updated_at": now.isoformat()}
    except Exception:
        stale = {"stale": True, "updated_at": now.isoformat()}
    _write_rate(stale)

def is_outdated(official_pct, resets_at, session_id):
    """
    Several sessions share rate_state.json, and an idle one keeps reporting old numbers.
    Within one 5h window the % only rises, so a lower reading for the same resets_at
    is rejected (and the sender logged).
    """
    try:
        prev = _read_json(RATE_FILE)
        if not (prev.get("resets_at") == resets_at and prev.get("official_pct") is not None
                and float(official_pct) < float(prev["official_pct"])):
            return False
    except Exception:
        return False
    _log(f"ignored stale official_pct={official_pct} < {prev['official_pct']} "
         f"session={str(session_id)[:12]}")
    return True

def build_rate(data):
    """The rate_state.json contents for a payload that has a 5h percentage."""
    limits = data.get("rate_limits") or {}
    five   = limits.get("five_hour") or {}
    week   = limits.get("seven_day") or {}
    ctx    = (data.get("context_window") or {}).get("used_percentage")
    rate = {
        "official_pct": float(five["used_percentage"]),
        "resets_at":    five.get("resets_at"),
        "ctx_pct":      float(ctx) if ctx is not None else None,
        "updated_at":   datetime.now(timezone.utc).isoformat(),
    }
    if week.get("used_percentage") is not None:
        rate["seven_day_pct"] = float(week["used_percentage"])
    if week.get("resets_at") is not None:
        rate["seven_day_resets_at"] = week["resets_at"]
    return rate

def derive_limits(rate):
    """
    Back-calculate limits from the official weekly % and this device's token counts,
    adding estimated percentages to `rate`. Returns the limits, or {} if unknown.

    limit_h5 is left out on purpose: the 5h window resets at a fixed time while the token
    count is rolling, which inflates it. It stays as the user set it. With several devices
    on one account this hook sees only local tokens, so app.py does the calculation.
    """
    try:
        windows = _read_json(STATE_FILE).get("windows", {})
    except Exception:
        windows = {}
    multi_user = (_read_json(os.path.join(BASE_DIR, "config.json")) or {}).get("multi_user", False)
    week_pct, tokens_d7 = rate.get("seven_day_pct"), windows.get("d7", 0)
    if not (week_pct and week_pct > MIN_WEEK_PCT and tokens_d7 > 0) or multi_user:
        return {}

    limit_d7 = round(tokens_d7 / (week_pct / 100))
    limits = {"limit_d7": limit_d7,
              "limit_h24": round(limit_d7 / 7),
              "limit_d30": round(limit_d7 * 30 / 7)}  # 4 weeks + 2 days = 30/7 weeks
    for window in ("h24", "d30"):
        limit = limits[f"limit_{window}"]
        if limit > 0:
            rate[f"{window}_est_pct"] = round(min(100, windows.get(window, 0) / limit * 100), 1)
    return limits

def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        return

    five = (data.get("rate_limits") or {}).get("five_hour") or {}
    if five.get("used_percentage") is None:
        mark_stale()
        return
    if is_outdated(five["used_percentage"], five.get("resets_at"), data.get("session_id")):
        return

    rate   = build_rate(data)
    limits = derive_limits(rate)
    if limits:  # keep config.json current so the dashboard stays accurate
        try:
            config_store.update(os.path.join(BASE_DIR, "config.json"),
                                lambda config: config.update(limits))
        except Exception as e:
            _log(f"limits not saved: {e}")
    _write_rate(rate, indent=2)

if __name__ == "__main__":
    main()

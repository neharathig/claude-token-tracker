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

def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        return

    rl  = data.get("rate_limits") or {}
    fh  = rl.get("five_hour") or {}
    sd  = rl.get("seven_day") or {}

    official_pct        = fh.get("used_percentage")
    resets_at           = fh.get("resets_at")
    seven_day_pct       = sd.get("used_percentage")
    seven_day_resets_at = sd.get("resets_at")
    cw            = data.get("context_window") or {}
    ctx_pct       = cw.get("used_percentage")

    if official_pct is None:
        # No rate-limit data in this call — keep existing data, only add stale flag.
        # Preserving official_pct / resets_at prevents a jarring drop to the JSONL
        # fallback. The window-expiry guard in app.py will discard stale official_pct
        # once resets_at passes, so the percentage still resets correctly.
        try:
            with open(RATE_FILE) as f:
                existing = json.load(f)
            updated_at = existing.get("updated_at")
            if updated_at:
                from datetime import timezone as _tz
                age = (datetime.now(_tz.utc) - datetime.fromisoformat(updated_at)).total_seconds()
                if age < STALE_AFTER:  # fresh enough — leave file untouched
                    return
            # Stale: keep all existing fields, just mark as stale
            stale = {**existing, "stale": True, "updated_at": datetime.now(timezone.utc).isoformat()}
        except Exception:
            stale = {"stale": True, "updated_at": datetime.now(timezone.utc).isoformat()}
        fd, tmp = tempfile.mkstemp(dir=BASE_DIR, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(stale, f)
            os.replace(tmp, RATE_FILE)
        except Exception as e:
            _log(f"could not mark reading stale: {e}")
            try: os.unlink(tmp)
            except OSError: pass
        return

    # Several Claude Code sessions share this one file. An idle session keeps reporting
    # the rate-limit numbers from its last API response, so it can overwrite a newer,
    # higher reading with an old, lower one. Within one 5h window the % only ever rises,
    # so reject any lower reading for the same resets_at (and log who sent it).
    try:
        with open(RATE_FILE) as f:
            prev = json.load(f)
        if (prev.get("resets_at") == resets_at and prev.get("official_pct") is not None
                and float(official_pct) < float(prev["official_pct"])):
            try:
                with open(os.path.join(BASE_DIR, "hook_debug.log"), "a") as lf:
                    lf.write(f"{datetime.now().strftime('%H:%M:%S')} statusline: ignored stale "
                             f"official_pct={official_pct} < {prev['official_pct']} "
                             f"session={str(data.get('session_id'))[:12]}\n")
            except Exception:
                pass
            return
    except Exception:
        pass

    rate = {
        "official_pct":        float(official_pct),
        "resets_at":           resets_at,
        "ctx_pct":             float(ctx_pct) if ctx_pct is not None else None,
        "updated_at":          datetime.now(timezone.utc).isoformat(),
    }
    if seven_day_pct is not None:
        rate["seven_day_pct"] = float(seven_day_pct)
    if seven_day_resets_at is not None:
        rate["seven_day_resets_at"] = seven_day_resets_at

    # Read token windows from state.json (read-only)
    try:
        with open(STATE_FILE) as f:
            windows = json.load(f).get("windows", {})
    except Exception:
        windows = {}

    tokens_h5  = windows.get("h5",  0)
    tokens_d7  = windows.get("d7",  0)
    tokens_h24 = windows.get("h24", 0)
    tokens_d30 = windows.get("d30", 0)
    s7pct      = rate.get("seven_day_pct")

    # Back-calculate limits from official % + actual token counts.
    # limit_h5 is intentionally excluded: the 5h window resets at a fixed time, so the
    # JSONL rolling-window token count and official_pct refer to different windows unless
    # the scan happened at the exact reset moment — causing wildly inflated values.
    # Keep limit_h5 as the user-calibrated value in config.json.
    # The 7d window is long enough that a few hours of JSONL staleness is negligible.
    computed = {}
    # multi_user = same account on several devices: the % covers all of them, but this
    # hook only sees local tokens, so app.py computes the limits from combined usage.
    try:
        with open(os.path.join(BASE_DIR, "config.json")) as f:
            _multi = json.load(f).get("multi_user", False)
    except Exception:
        _multi = False
    if s7pct and s7pct > MIN_WEEK_PCT and tokens_d7 > 0 and not _multi:
        limit_d7  = round(tokens_d7 / (s7pct / 100))
        limit_h24 = round(limit_d7 / 7)
        limit_d30 = round(limit_d7 * 30 / 7)   # 4 weeks + 2 days = 30/7 × 7d limit
        computed["limit_d7"]  = limit_d7
        computed["limit_h24"] = limit_h24
        computed["limit_d30"] = limit_d30
        # Est % for 24h and 30d windows
        if limit_h24 > 0:
            rate["h24_est_pct"] = round(min(100, tokens_h24 / limit_h24 * 100), 1)
        if limit_d30 > 0:
            rate["d30_est_pct"] = round(min(100, tokens_d30 / limit_d30 * 100), 1)

    # Auto-update config.json with computed limits so the dashboard stays accurate
    if computed:
        try:
            config_store.update(os.path.join(BASE_DIR, "config.json"),
                                lambda config: config.update(computed))
        except Exception as e:
            _log(f"limits not saved: {e}")

    # Atomic write to rate_state.json
    fd, tmp = tempfile.mkstemp(dir=BASE_DIR, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(rate, f, indent=2)
        os.replace(tmp, RATE_FILE)
    except Exception as e:
        _log(f"rate_state.json not written: {e}")
        try: os.unlink(tmp)
        except OSError: pass

if __name__ == "__main__":
    main()

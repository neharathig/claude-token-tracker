#!/usr/bin/env python3
"""
Claude Code Stop hook — multi-window token tracking.

Counts: input_tokens + cache_creation_input_tokens + output_tokens per message.
Deduplicates within a 1-second window to avoid double-counting streaming writes.
Excludes cache_read_input_tokens (cached context re-read, not new cost).
"""
import json, sys, os, tempfile
from datetime import datetime, timezone, timedelta

BASE_DIR     = "/Users/malani/Documents/Claude Token Tracker"
PROJECTS_DIR = os.path.expanduser("~/.claude/projects")
CONFIG_FILE  = os.path.join(BASE_DIR, "config.json")
STATE_FILE   = os.path.join(BASE_DIR, "state.json")
DEBUG_FILE   = os.path.join(BASE_DIR, "hook_debug.log")

def log(msg):
    try:
        if os.path.exists(DEBUG_FILE) and os.path.getsize(DEBUG_FILE) > 500_000:
            with open(DEBUG_FILE, "w") as f:  # truncate when > 500 KB
                f.write(f"{datetime.now().strftime('%H:%M:%S')} [log rotated]\n")
    except Exception:
        pass
    with open(DEBUG_FILE, "a") as f:
        f.write(f"{datetime.now().strftime('%H:%M:%S')} {msg}\n")

def parse_ts(s):
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None

def parse_file(path):
    """
    Returns list of (utc_datetime, tokens) for every assistant message.
    Deduplicates within the same second (guards against streaming double-writes).
    """
    rows = []
    seen = set()
    try:
        with open(path, "r", errors="replace") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    e = json.loads(raw)
                    # Only count assistant turns — human/tool/system have no usage
                    if e.get("type") != "assistant":
                        continue
                    ts = parse_ts(e.get("timestamp", ""))
                    if ts is None:
                        continue
                    u   = e.get("usage") or e.get("message", {}).get("usage") or {}
                    inp = int(u.get("input_tokens",               0) or 0)
                    cc  = int(u.get("cache_creation_input_tokens", 0) or 0)
                    out = int(u.get("output_tokens",               0) or 0)
                    tok = inp + cc + out
                    if tok == 0:
                        continue
                    # Dedup key: same second + same cache_creation + same output
                    # catches streaming entries written twice for the same API call
                    key = (ts.isoformat()[:19], cc, out)
                    if key in seen:
                        continue
                    seen.add(key)
                    rows.append((ts, tok))
                except Exception:
                    pass
    except Exception as e:
        log(f"ERROR reading {os.path.basename(path)}: {e}")
    return rows

def bucket(all_rows, now):
    cuts = {
        "h5":  now - timedelta(hours=5),
        "h24": now - timedelta(hours=24),
        "d7":  now - timedelta(days=7),
        "d30": now - timedelta(days=30),
    }
    totals = {k: 0 for k in cuts}
    for ts, tok in all_rows:
        for k, cut in cuts.items():
            if ts >= cut:
                totals[k] += tok
    return totals

def scan_all(file_cache):
    """Walk all project JSONL files; mtime cache skips unchanged files."""
    new_cache = {}
    all_rows  = []
    hits = misses = 0

    for root, _, fnames in os.walk(PROJECTS_DIR):
        for fname in fnames:
            if not fname.endswith(".jsonl"):
                continue
            path = os.path.join(root, fname)
            try:
                mtime  = os.path.getmtime(path)
                cached = file_cache.get(path, {})
                if cached.get("mtime") == mtime:
                    rows = [(parse_ts(r[0]), r[1]) for r in cached["rows"]]
                    rows = [(ts, tok) for ts, tok in rows if ts]
                    hits += 1
                else:
                    rows   = parse_file(path)
                    misses += 1
                new_cache[path] = {
                    "mtime": mtime,
                    "rows":  [[ts.isoformat(), tok] for ts, tok in rows],
                }
                all_rows.extend(rows)
            except Exception as e:
                log(f"SKIP {os.path.basename(path)}: {e}")

    log(f"scan: {hits} cached, {misses} re-parsed, total_rows={len(all_rows)}")
    return all_rows, new_cache

def main():
    try:
        data = json.load(sys.stdin)
    except Exception as e:
        log(f"ERROR reading stdin: {e}")
        return

    session_id = data.get("session_id", "unknown")
    log(f"fired session={session_id[:12]}…")

    try:
        with open(CONFIG_FILE) as f:
            config = json.load(f)
    except Exception:
        config = {}

    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
    except Exception:
        state = {}

    try:
        file_cache      = {k: v for k, v in state.get("file_cache", {}).items() if os.path.exists(k)}
        now             = datetime.now(timezone.utc)
        all_rows, new_cache = scan_all(file_cache)
        windows         = bucket(all_rows, now)
        limit_h5        = int(config.get("limit_h5", 3_454_000))

        pct_h5 = windows['h5'] / limit_h5 * 100 if limit_h5 else 0
        log(f"5h={windows['h5']:,}  limit={limit_h5:,}  pct={pct_h5:.1f}%  24h={windows['h24']:,}")

        daily = {}
        for i in range(7):
            day = (now - timedelta(days=6-i)).strftime("%Y-%m-%d")
            daily[day] = 0
        for ts, tok in all_rows:
            day = ts.strftime("%Y-%m-%d")
            if day in daily:
                daily[day] += tok

        new_state = {
            **state,
            "tokens_used":  windows["h5"],
            "tokens_left":  max(0, limit_h5 - windows["h5"]),
            "last_updated": now.isoformat(),
            "total_budget": limit_h5,
            "windows":      windows,
            "daily_buckets": daily,
            "file_cache":   new_cache,
            "current_session": session_id,
        }
        fd, tmp = tempfile.mkstemp(dir=BASE_DIR, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(new_state, f, indent=2)
            os.replace(tmp, STATE_FILE)
        except Exception as e:
            try: os.unlink(tmp)
            except: pass
            log(f"ERROR writing state: {e}")
    except Exception as e:
        log(f"ERROR in main scan: {e}")

if __name__ == "__main__":
    main()

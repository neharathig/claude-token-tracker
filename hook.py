#!/usr/bin/env python3
"""
Claude Code Stop hook — multi-window token tracking.

Counts: input_tokens + cache_creation_input_tokens + output_tokens per message.
Deduplicates within a 1-second window to avoid double-counting streaming writes.
Excludes cache_read_input_tokens (cached context re-read, not new cost).
"""
import json, sys, os, tempfile, socket
from datetime import datetime, timezone, timedelta

import config_store
from gist_client import GistClient

BASE_DIR     = os.path.dirname(os.path.abspath(__file__))
PROJECTS_DIR = os.path.expanduser("~/.claude/projects")
CONFIG_FILE  = os.path.join(BASE_DIR, "config.json")
DEBUG_FILE   = os.path.join(BASE_DIR, "hook_debug.log")

HOSTNAME          = socket.gethostname()
STATE_FILE        = os.path.join(BASE_DIR, f"state_{HOSTNAME}.json")
REGISTRY_FILENAME = "claude_tracker_registry.json"
MAX_LOG_BYTES     = 500_000
DEFAULT_LIMIT_H5  = 3_454_000   # same as app.DEFAULT_CONFIG

def log(msg):
    try:
        if os.path.exists(DEBUG_FILE) and os.path.getsize(DEBUG_FILE) > MAX_LOG_BYTES:
            with open(DEBUG_FILE, "w") as f:  # truncate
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


def _search_for_registry(client):
    """Returns the registry's gist_id, '' if there is none, None if the search failed."""
    try:
        gist_id = client.find(REGISTRY_FILENAME)
        if gist_id:
            log(f"registry found: {gist_id[:8]}…")
        return gist_id
    except Exception as e:
        log(f"registry search failed: {e}")
        return None

def _update_registry(registry_gist_id, device_gist_id, client):
    """Read registry, upsert this device's entry, write back."""
    raw      = client.files(registry_gist_id).get(REGISTRY_FILENAME, {}).get("content", "{}")
    registry = json.loads(raw)
    registry.setdefault("devices", {})[HOSTNAME] = {
        "gist_id":   device_gist_id,
        "last_seen": datetime.now(timezone.utc).isoformat(),
    }
    client.update(registry_gist_id, {REGISTRY_FILENAME: json.dumps(registry, indent=2)})
    log(f"registry updated: {len(registry['devices'])} device(s) registered")

def _save_config_updates(updates):
    """Merge updates into config.json."""
    def merge(cfg):
        for k, v in updates.items():
            if isinstance(v, dict):
                cfg.setdefault(k, {}).update(v)
            else:
                cfg[k] = v
    try:
        config_store.update(CONFIG_FILE, merge)
    except Exception as e:
        log(f"ERROR saving config: {e}")

def _push_device_gist(client, state, config, cfg_updates):
    """Upload this device's state, creating its gist on first run. Returns the gist ID."""
    files   = {f"state_{HOSTNAME}.json": json.dumps(state, indent=2)}
    gist_id = config.get("gists", {}).get(HOSTNAME, "")
    if gist_id:
        client.update(gist_id, files)
        log(f"device gist updated: {gist_id[:8]}…")
    else:
        gist_id = client.create(f"Claude Token Tracker — {HOSTNAME}", files)
        cfg_updates.setdefault("gists", {})[HOSTNAME] = gist_id
        log(f"device gist created: {gist_id[:8]}…")
    return gist_id

def _find_or_create_registry(client, config):
    """ID of the shared registry gist, or a false value if it can't be had right now."""
    registry_id = config.get("registry_gist_id", "") or _search_for_registry(client)
    if registry_id == "":  # None: unknown, so don't create a second one
        try:
            registry_id = client.create(
                "Claude Token Tracker — Device Registry",
                {REGISTRY_FILENAME: json.dumps({"devices": {}}, indent=2)})
            log(f"registry gist created: {registry_id[:8]}…")
        except Exception as e:
            log(f"registry gist creation failed: {e}")
    return registry_id

def push_gist(state, config):
    """
    Sync this device: push its state to its own private gist, find or create the shared
    registry gist, and list this device there so the others can discover it.
    """
    pat = config.get("github_pat", "").strip()
    if not pat or not config.get("multi_user", False):
        return
    client      = GistClient(pat)
    cfg_updates = {}
    try:
        device_gist_id = _push_device_gist(client, state, config, cfg_updates)
    except Exception as e:
        log(f"device gist push failed: {e}")
        return

    registry_id = _find_or_create_registry(client, config)
    if registry_id:
        cfg_updates["registry_gist_id"] = registry_id
        try:
            _update_registry(registry_id, device_gist_id, client)
        except Exception as e:
            log(f"registry update failed: {e}")
    if cfg_updates:
        _save_config_updates(cfg_updates)


def _migrate_legacy_state():
    """state.json → state_<hostname>.json, on first run."""
    legacy = os.path.join(BASE_DIR, "state.json")
    if os.path.exists(legacy) and not os.path.exists(STATE_FILE):
        try:
            os.rename(legacy, STATE_FILE)
            log(f"migrated state.json → state_{HOSTNAME}.json")
        except Exception as e:
            log(f"migration failed: {e}")

def _read_or_empty(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}

def _daily_totals(rows, now):
    """Tokens per local day for the last seven days, as the dashboard shows them."""
    today = now.astimezone()
    daily = {(today - timedelta(days=6 - i)).strftime("%Y-%m-%d"): 0 for i in range(7)}
    for ts, tok in rows:
        day = ts.astimezone().strftime("%Y-%m-%d")
        if day in daily:
            daily[day] += tok
    return daily

def build_state(state, config, session_id):
    """Scan the logs and return the new contents of this device's state file."""
    file_cache = {k: v for k, v in state.get("file_cache", {}).items() if os.path.exists(k)}
    now = datetime.now(timezone.utc)
    rows, new_cache = scan_all(file_cache)
    windows  = bucket(rows, now)
    limit_h5 = int(config.get("limit_h5", DEFAULT_LIMIT_H5))
    pct_h5   = windows['h5'] / limit_h5 * 100 if limit_h5 else 0
    log(f"5h={windows['h5']:,}  limit={limit_h5:,}  pct={pct_h5:.1f}%  24h={windows['h24']:,}")
    return {
        **state,
        "tokens_used":     windows["h5"],
        "tokens_left":     max(0, limit_h5 - windows["h5"]),
        "last_updated":    now.isoformat(),
        "total_budget":    limit_h5,
        "windows":         windows,
        "daily_buckets":   _daily_totals(rows, now),
        "file_cache":      new_cache,
        "current_session": session_id,
        "hostname":        HOSTNAME,
    }

def _write_state(state):
    fd, tmp = tempfile.mkstemp(dir=BASE_DIR, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, STATE_FILE)
        return True
    except Exception as e:
        try: os.unlink(tmp)
        except OSError: pass
        log(f"ERROR writing state: {e}")
        return False

def main():
    _migrate_legacy_state()
    try:
        data = json.load(sys.stdin)
    except Exception as e:
        log(f"ERROR reading stdin: {e}")
        return
    session_id = data.get("session_id", "unknown")
    log(f"fired session={session_id[:12]}…")

    config = _read_or_empty(CONFIG_FILE)
    state  = _read_or_empty(STATE_FILE)
    try:
        new_state = build_state(state, config, session_id)
        if _write_state(new_state):
            # file_cache is too large to sync and not needed by other devices
            push_gist({k: v for k, v in new_state.items() if k != "file_cache"}, config)
    except Exception as e:
        log(f"ERROR in main scan: {e}")

if __name__ == "__main__":
    main()

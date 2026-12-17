#!/usr/bin/env python3
"""
Claude Code Stop hook — multi-window token tracking.

Counts: input_tokens + cache_creation_input_tokens + output_tokens per message.
Deduplicates within a 1-second window to avoid double-counting streaming writes.
Excludes cache_read_input_tokens (cached context re-read, not new cost).
"""
import json, sys, os, tempfile, socket, urllib.request, urllib.error, ssl
from datetime import datetime, timezone, timedelta

try:
    import certifi as _certifi
    _SSL_CTX = ssl.create_default_context(cafile=_certifi.where())
except Exception:
    _SSL_CTX = ssl.create_default_context()

BASE_DIR     = os.path.dirname(os.path.abspath(__file__))
PROJECTS_DIR = os.path.expanduser("~/.claude/projects")
CONFIG_FILE  = os.path.join(BASE_DIR, "config.json")
DEBUG_FILE   = os.path.join(BASE_DIR, "hook_debug.log")

HOSTNAME          = socket.gethostname()
STATE_FILE        = os.path.join(BASE_DIR, f"state_{HOSTNAME}.json")
REGISTRY_FILENAME = "claude_tracker_registry.json"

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


def _gist_headers(pat):
    return {
        "Authorization": f"token {pat}",
        "Accept":        "application/vnd.github+json",
        "Content-Type":  "application/json",
        "User-Agent":    "claude-token-tracker/1.0",
    }

def _urlopen(req, timeout=10):
    return urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX)

def _search_for_registry(headers):
    """Search the user's gists for the shared registry file. Returns gist_id or ''."""
    req = urllib.request.Request(
        "https://api.github.com/gists?per_page=100",
        headers={k: v for k, v in headers.items() if k != "Content-Type"},
    )
    try:
        with _urlopen(req) as resp:
            for g in json.loads(resp.read()):
                if REGISTRY_FILENAME in g.get("files", {}):
                    log(f"registry found: {g['id'][:8]}…")
                    return g["id"]
    except Exception as e:
        log(f"registry search failed: {e}")
    return ""

def _update_registry(registry_gist_id, device_gist_id, headers):
    """Read registry, upsert this device's entry, write back."""
    url = f"https://api.github.com/gists/{registry_gist_id}"
    get_headers = {k: v for k, v in headers.items() if k != "Content-Type"}
    req = urllib.request.Request(url, headers=get_headers)
    with _urlopen(req) as resp:
        data     = json.loads(resp.read())
        raw      = data["files"].get(REGISTRY_FILENAME, {}).get("content", "{}")
        registry = json.loads(raw)

    registry.setdefault("devices", {})[HOSTNAME] = {
        "gist_id":   device_gist_id,
        "last_seen": datetime.now(timezone.utc).isoformat(),
    }
    payload = json.dumps({
        "files": {REGISTRY_FILENAME: {"content": json.dumps(registry, indent=2)}}
    }).encode()
    req = urllib.request.Request(url, data=payload, headers=headers, method="PATCH")
    with _urlopen(req):
        pass
    log(f"registry updated: {len(registry['devices'])} device(s) registered")

def _save_config_updates(updates):
    """Merge updates into config.json atomically."""
    try:
        with open(CONFIG_FILE) as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
    for k, v in updates.items():
        if isinstance(v, dict):
            cfg.setdefault(k, {}).update(v)
        else:
            cfg[k] = v
    fd, tmp = tempfile.mkstemp(dir=BASE_DIR, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp, CONFIG_FILE)
    except Exception as e:
        try: os.unlink(tmp)
        except: pass
        log(f"ERROR saving config: {e}")

def push_gist(state, config):
    """
    Three-step sync:
      1. Push this device's state to its own private Gist (create on first run).
      2. Find or create the shared Registry Gist for the account.
      3. Write this device's Gist ID into the registry so other devices discover it.
    """
    pat = config.get("github_pat", "").strip()
    if not pat or not config.get("multi_user", False):
        return

    headers      = _gist_headers(pat)
    filename     = f"state_{HOSTNAME}.json"
    content      = json.dumps(state, indent=2)
    cfg_updates  = {}

    # ── 1. Push own device Gist ──────────────────────────────────────────────
    device_gist_id = config.get("gists", {}).get(HOSTNAME, "")
    try:
        if device_gist_id:
            url     = f"https://api.github.com/gists/{device_gist_id}"
            payload = json.dumps({"files": {filename: {"content": content}}}).encode()
            req     = urllib.request.Request(url, data=payload, headers=headers, method="PATCH")
            with _urlopen(req):
                pass
            log(f"device gist updated: {device_gist_id[:8]}…")
        else:
            url     = "https://api.github.com/gists"
            payload = json.dumps({
                "description": f"Claude Token Tracker — {HOSTNAME}",
                "public": False,
                "files": {filename: {"content": content}},
            }).encode()
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            with _urlopen(req) as resp:
                device_gist_id = json.loads(resp.read())["id"]
            cfg_updates.setdefault("gists", {})[HOSTNAME] = device_gist_id
            log(f"device gist created: {device_gist_id[:8]}…")
    except Exception as e:
        log(f"device gist push failed: {e}")
        return   # don't proceed to registry if device push failed

    # ── 2. Find or create Registry Gist ─────────────────────────────────────
    registry_gist_id = config.get("registry_gist_id", "")
    if not registry_gist_id:
        registry_gist_id = _search_for_registry(headers)
    if not registry_gist_id:
        try:
            payload = json.dumps({
                "description": "Claude Token Tracker — Device Registry",
                "public": False,
                "files": {REGISTRY_FILENAME: {"content": json.dumps({"devices": {}}, indent=2)}},
            }).encode()
            req = urllib.request.Request(
                "https://api.github.com/gists", data=payload, headers=headers, method="POST"
            )
            with _urlopen(req) as resp:
                registry_gist_id = json.loads(resp.read())["id"]
            log(f"registry gist created: {registry_gist_id[:8]}…")
        except Exception as e:
            log(f"registry gist creation failed: {e}")

    if registry_gist_id:
        cfg_updates["registry_gist_id"] = registry_gist_id

    # ── 3. Update registry with this device's entry ──────────────────────────
    if registry_gist_id:
        try:
            _update_registry(registry_gist_id, device_gist_id, headers)
        except Exception as e:
            log(f"registry update failed: {e}")

    # ── 4. Persist any new IDs to config.json ───────────────────────────────
    if cfg_updates:
        _save_config_updates(cfg_updates)


def main():
    # Migrate legacy state.json → state_<hostname>.json on first run
    legacy = os.path.join(BASE_DIR, "state.json")
    if os.path.exists(legacy) and not os.path.exists(STATE_FILE):
        try:
            os.rename(legacy, STATE_FILE)
            log(f"migrated state.json → state_{HOSTNAME}.json")
        except Exception as e:
            log(f"migration failed: {e}")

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
            "hostname":     HOSTNAME,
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
            return

        # Push to GitHub Gist (omit file_cache — too large, not needed remotely)
        gist_state = {k: v for k, v in new_state.items() if k != "file_cache"}
        push_gist(gist_state, config)

    except Exception as e:
        log(f"ERROR in main scan: {e}")

if __name__ == "__main__":
    main()

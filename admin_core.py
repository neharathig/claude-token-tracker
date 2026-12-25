"""
Shared logic for per-device limits. Separate from the tracker: reads config.json and
rate_state.json, never writes them.

Storage is one private gist, one file per writer:
  claude_tracker_policy.json          written by admin Macs
  claude_tracker_usage_<host>.json    written by that device
"""
import hashlib, hmac, json, os, platform, re, socket, tempfile, time, urllib.request
from datetime import datetime

import hook  # reuses parse_file and the TLS context; hook.main() is not run

BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
RATE_FILE   = os.path.join(BASE_DIR, "rate_state.json")
CACHE_FILE  = os.path.join(BASE_DIR, "limits_cache.json")

IS_MAC      = platform.system() == "Darwin"
POLICY_FILE = "claude_tracker_policy.json"
USAGE_PRE   = "claude_tracker_usage_"
WINDOWS     = {"h5": 5 * 3600, "d7": 7 * 86400}
RATE_KEYS   = {"h5": ("official_pct", "resets_at"),
               "d7": ("seven_day_pct", "seven_day_resets_at")}
SAME_RESET  = 120  # seconds of tolerance when matching windows
API_TIMEOUT    = 6        # seconds; short, because a prompt waits on it
MAX_GIST_PAGES = 10       # 100 gists a page
HASH_ROUNDS    = 600_000  # PBKDF2; changing this invalidates the saved password
ID_FILE     = os.path.join(BASE_DIR, "device_id")


def device_id(path):
    """
    This device's key in limits and reports. Saved on first use (as the computer name
    then), so renaming the computer later doesn't detach it from its limit.
    """
    try:
        with open(path, encoding="utf-8") as f:
            saved = f.read().strip()
        if saved:
            return saved
    except OSError:
        pass
    name = socket.gethostname()
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(name)
    except OSError:
        pass
    return name


HOST = device_id(ID_FILE)


def read_json(path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return {}


def write_json(path, data):
    fd, tmp = tempfile.mkstemp(dir=BASE_DIR, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def token():
    return read_json(CONFIG_FILE).get("github_pat", "").strip()


# ─── Gist ───────────────────────────────────────────────────────────────────

def api(url, body=None, method="GET", timeout=API_TIMEOUT):
    req = urllib.request.Request(
        url, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"token {token()}",
                 "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json",
                 "User-Agent": "claude-token-tracker/1.0"})
    with hook._urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def find_gist():
    """ID of the limits gist, or '' if there is none yet. Raises if GitHub is unreachable."""
    cached = read_json(CACHE_FILE).get("gist_id")
    if cached:
        return cached
    for page in range(1, MAX_GIST_PAGES + 1):
        gists = api(f"https://api.github.com/gists?per_page=100&page={page}")
        for g in gists:
            if POLICY_FILE in g.get("files", {}):
                return g["id"]
        if len(gists) < 100:
            break
    return ""


def fetch():
    """Return {gist_id, policy, reports}. Falls back to the last good copy when offline."""
    cache = read_json(CACHE_FILE)
    if not token():
        return {**cache, "online": False}
    try:
        gist_id = find_gist()
        if not gist_id:
            return {"gist_id": "", "policy": {}, "reports": {}, "online": True}
        files = api(f"https://api.github.com/gists/{gist_id}")["files"]
        policy, reports = {}, {}
        for name, f in files.items():
            content = f.get("content", "")
            if f.get("truncated"):
                continue
            if name == POLICY_FILE:
                policy = json.loads(content)
            elif name.startswith(USAGE_PRE):
                report = json.loads(content)
                reports[report["host"]] = report
        data = {"gist_id": gist_id, "policy": policy, "reports": reports}
        write_json(CACHE_FILE, data)
        return {**data, "online": True}
    except Exception as e:
        hook.log(f"limits: fetch failed: {e}")
        return {**cache, "online": False}


def save_policy(gist_id, policy):
    """Write the policy, creating the gist on first use. Returns the gist ID."""
    policy["updated_at"] = datetime.now().astimezone().isoformat()
    files = {POLICY_FILE: {"content": json.dumps(policy, indent=2)}}
    if gist_id:
        api(f"https://api.github.com/gists/{gist_id}", {"files": files}, "PATCH")
    else:
        gist_id = api("https://api.github.com/gists", {
            "description": "Claude Token Tracker — Device Limits",
            "public": False, "files": files}, "POST")["id"]
    cache = read_json(CACHE_FILE)
    write_json(CACHE_FILE, {**cache, "gist_id": gist_id, "policy": policy})
    return gist_id


# ─── Usage ──────────────────────────────────────────────────────────────────

def current_readings(reports, now):
    """Newest official account-wide % per window, from this device and all reports."""
    rate = read_json(RATE_FILE)
    out = {}
    for w, (pct_key, reset_key) in RATE_KEYS.items():
        seen = [r.get("readings", {}).get(w) for r in reports.values()]
        seen.append({"pct": rate.get(pct_key), "resets_at": rate.get(reset_key)})
        live = [s for s in seen if s and s.get("pct") is not None
                and (s.get("resets_at") or 0) > now]
        if not live:
            continue
        newest = max(s["resets_at"] for s in live)
        out[w] = {"resets_at": newest,
                  "pct": max(s["pct"] for s in live if newest - s["resets_at"] <= SAME_RESET)}
    return out


def local_tokens(readings):
    """This device's tokens since the start of each current window."""
    starts = {w: r["resets_at"] - WINDOWS[w] for w, r in readings.items()}
    totals = {w: 0 for w in starts}
    if not starts:
        return totals
    earliest = min(starts.values())
    for root, _, names in os.walk(hook.PROJECTS_DIR):
        for name in names:
            path = os.path.join(root, name)
            try:
                if not name.endswith(".jsonl") or os.path.getmtime(path) < earliest:
                    continue
            except OSError:
                continue
            for ts, tok in hook.parse_file(path):
                for w, start in starts.items():
                    if ts.timestamp() >= start:
                        totals[w] += tok
    return totals


def make_report(reports, now):
    readings = current_readings(reports, now)
    return {"host": HOST, "hostname": socket.gethostname(),
            "os": platform.system(), "updated_at": now,
            "readings": readings, "tokens": local_tokens(readings)}


def publish(data):
    """Refresh this device's report and upload it. Mutates data['reports']."""
    reports = data.setdefault("reports", {})
    reports[HOST] = make_report(reports, time.time())
    if not (data.get("online") and data.get("gist_id")):
        return
    name = USAGE_PRE + re.sub(r"[^A-Za-z0-9._-]", "_", HOST) + ".json"
    try:
        api(f"https://api.github.com/gists/{data['gist_id']}",
            {"files": {name: {"content": json.dumps(reports[HOST])}}}, "PATCH")
    except Exception as e:
        hook.log(f"limits: report upload failed: {e}")


def device_usage(reports, now):
    """
    {host: {window: percent of the ACCOUNT limit}}. Estimate: the official account %
    split between devices in proportion to the tokens each one reported.
    """
    readings = current_readings(reports, now)
    out = {h: {w: 0.0 for w in WINDOWS} for h in reports}
    for w, reading in readings.items():
        tokens = {
            h: r.get("tokens", {}).get(w, 0) for h, r in reports.items()
            if abs(r.get("readings", {}).get(w, {}).get("resets_at", 0)
                   - reading["resets_at"]) <= SAME_RESET}
        total = sum(tokens.values())
        for h, t in tokens.items():
            out[h][w] = reading["pct"] * t / total if total else 0.0
    return out


def status(used, rule, margin):
    if not rule.get("on"):
        return "off"
    if used >= rule["limit"]:
        return "blocked"
    if used >= rule["limit"] - margin:
        return "warning"
    return "ok"


# ─── Admin password ─────────────────────────────────────────────────────────

def hash_password(password, salt_hex):
    return hashlib.pbkdf2_hmac("sha256", password.encode(),
                               bytes.fromhex(salt_hex), HASH_ROUNDS).hex()


def check_login(policy, admin_id, password):
    admin = policy.get("admin") or {}
    if not admin:
        return False
    return (hmac.compare_digest(admin_id.encode(), admin["id"].encode()) and
            hmac.compare_digest(hash_password(password, admin["salt"]), admin["hash"]))

"""
Shared logic for per-device limits. Separate from the tracker: reads config.json and
rate_state.json, never writes them.

Storage is one private gist, one file per writer:
  claude_tracker_policy.json          written by admin Macs
  claude_tracker_usage_<host>.json    written by that device
"""
import hashlib, hmac, json, os, platform, re, socket, tempfile, time
from datetime import datetime

import hook  # reuses parse_file and log; hook.main() is not run
from gist_client import GistClient
from limits import WINDOWS

BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
RATE_FILE   = os.path.join(BASE_DIR, "rate_state.json")
CACHE_FILE  = os.path.join(BASE_DIR, "limits_cache.json")
USAGE_CACHE = os.path.join(BASE_DIR, "usage_cache.json")  # parsed logs

IS_MAC      = platform.system() == "Darwin"
POLICY_FILE = "claude_tracker_policy.json"
USAGE_PRE   = "claude_tracker_usage_"
SAME_RESET  = 120  # seconds of tolerance when matching windows
API_TIMEOUT    = 6        # seconds; short, because a prompt waits on it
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

def client():
    return GistClient(token(), timeout=API_TIMEOUT)


def find_gist():
    """ID of the limits gist, or '' if there is none yet. Raises if GitHub is unreachable."""
    cached = read_json(CACHE_FILE).get("gist_id")
    if cached:
        return cached
    return client().find(POLICY_FILE)


def fetch():
    """Return {gist_id, policy, reports}. Falls back to the last good copy when offline."""
    cache = read_json(CACHE_FILE)
    if not token():
        return {**cache, "online": False}
    try:
        gist_id = find_gist()
        if not gist_id:
            return {"gist_id": "", "policy": {}, "reports": {}, "online": True}
        files = client().files(gist_id)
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
    files = {POLICY_FILE: json.dumps(policy, indent=2)}
    if gist_id:
        client().update(gist_id, files)
    else:
        gist_id = client().create("Claude Token Tracker — Device Limits", files)
    cache = read_json(CACHE_FILE)
    write_json(CACHE_FILE, {**cache, "gist_id": gist_id, "policy": policy})
    return gist_id


# ─── Usage ──────────────────────────────────────────────────────────────────

def current_readings(reports, now):
    """Newest official account-wide % per window, from this device and all reports."""
    rate = read_json(RATE_FILE)
    out = {}
    for window in WINDOWS:
        w    = window.key
        seen = [r.get("readings", {}).get(w) for r in reports.values()]
        seen.append({"pct": rate.get(window.pct_field), "resets_at": rate.get(window.reset_field)})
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
    starts = {w.key: readings[w.key]["resets_at"] - w.seconds for w in WINDOWS if w.key in readings}
    totals = {w: 0 for w in starts}
    if not starts:
        return totals
    for ts, tok in recent_rows(min(starts.values())):
        for w, start in starts.items():
            if ts >= start:
                totals[w] += tok
    return totals


def recent_rows(since):
    """
    (unix_time, tokens) from every log touched after `since`. Only files that changed
    are parsed again: this runs before each prompt, and the logs can be huge.
    """
    old, new, rows = read_json(USAGE_CACHE), {}, []
    for root, _, names in os.walk(hook.PROJECTS_DIR):
        for name in names:
            path = os.path.join(root, name)
            try:
                if not name.endswith(".jsonl"):
                    continue
                stat = os.stat(path)
                if stat.st_mtime < since:
                    continue
            except OSError:
                continue
            seen = [stat.st_mtime, stat.st_size]
            entry = old.get(path)
            if not entry or entry["seen"] != seen:
                entry = {"seen": seen,
                         "rows": [[ts.timestamp(), tok] for ts, tok in hook.parse_file(path)]}
            new[path] = entry
            rows.extend(entry["rows"])
    if new != old:
        try:
            write_json(USAGE_CACHE, new)
        except OSError as e:
            hook.log(f"limits: usage cache not saved: {e}")
    return rows


def make_report(reports, now):
    readings = current_readings(reports, now)
    return {"host": HOST, "hostname": socket.gethostname(),
            "os": platform.system(), "updated_at": now,
            "readings": readings, "tokens": local_tokens(readings)}


def publish(data):
    """Refresh this device's report and upload it. Mutates data['reports']."""
    reports = data.setdefault("reports", {})
    sent = reports.get(HOST)  # the copy GitHub already has
    report = reports[HOST] = make_report(reports, time.time())
    if not (data.get("online") and data.get("gist_id")):
        return
    if sent and all(sent.get(k) == report[k] for k in ("tokens", "readings", "hostname")):
        return
    name = USAGE_PRE + re.sub(r"[^A-Za-z0-9._-]", "_", HOST) + ".json"
    try:
        client().update(data["gist_id"], {name: json.dumps(reports[HOST])})
    except Exception as e:
        hook.log(f"limits: report upload failed: {e}")


def device_usage(reports, now):
    """
    {host: {window: percent of the ACCOUNT limit}}. Estimate: the official account %
    split between devices in proportion to the tokens each one reported.
    """
    readings = current_readings(reports, now)
    out = {h: {w.key: 0.0 for w in WINDOWS} for h in reports}
    for w, reading in readings.items():
        tokens = {
            h: r.get("tokens", {}).get(w, 0) for h, r in reports.items()
            if abs(r.get("readings", {}).get(w, {}).get("resets_at", 0)
                   - reading["resets_at"]) <= SAME_RESET}
        total = sum(tokens.values())
        for h, t in tokens.items():
            out[h][w] = reading["pct"] * t / total if total else 0.0
    return out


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

#!/usr/bin/env python3
"""Claude Token Tracker — macOS menu bar app with settings web UI."""
import rumps
import json
import os
import tempfile
import threading
import subprocess
import socket
import time
import urllib.request
import urllib.error
import ssl

try:
    import certifi as _certifi
    _SSL_CTX = ssl.create_default_context(cafile=_certifi.where())
except Exception:
    _SSL_CTX = ssl.create_default_context()
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime, timezone

import admin_web
import config_store
import hook

import io as _io

try:
    from PIL import Image, ImageDraw
    import math as _math
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

try:
    from AppKit import NSImage, NSBezierPath, NSColor, NSBitmapImageRep
    HAS_APPKIT = True
except ImportError:
    HAS_APPKIT = False


BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
PORT        = 8765

GIST_TIMEOUT    = 10        # seconds per GitHub request
REMOTE_REFRESH  = 5 * 60    # seconds between fetches of other devices' usage
WEEK_SECONDS    = 7 * 86400
MIN_LIMIT_DRIFT = 0.01      # ignore recalculated limits that moved less than 1%
# Used only when a settings request leaves a limit out; the dashboard sends all four.
# These don't match DEFAULT_CONFIG; kept as they were.
POST_FALLBACK_LIMITS = {"limit_h5": 900_000, "limit_h24": 2_000_000,
                        "limit_d7": 10_000_000, "limit_d30": 35_000_000}

_LOCAL_HOSTNAME   = socket.gethostname()
_LOCAL_STATE_FILE = os.path.join(BASE_DIR, f"state_{_LOCAL_HOSTNAME}.json")
REGISTRY_FILENAME = "claude_tracker_registry.json"
# Legacy fallback: if device-specific file doesn't exist yet, fall back to state.json
# hook.py migrates it on its first run; app.py reads whichever exists
def _local_state_path():
    if os.path.exists(_LOCAL_STATE_FILE):
        return _LOCAL_STATE_FILE
    legacy = os.path.join(BASE_DIR, "state.json")
    if os.path.exists(legacy):
        return legacy
    return _LOCAL_STATE_FILE

STATE_FILE  = _local_state_path()  # used for /api/reset

DEFAULT_CONFIG = {
    "warn_at":    50,
    "stop_at":    60,
    "limit_h5":   3_454_000,
    "limit_h24":  494_000,
    "limit_d7":   3_454_000,
    "limit_d30":  14_803_000,
    "multi_user": False,
}

# ─── Helpers ────────────────────────────────────────────────────────────────

def _log(message):
    """Record a problem in hook_debug.log. Logging must never stop the app."""
    try:
        hook.log(f"app: {message}")
    except OSError:
        pass

_file_cache = {"config_mtime": None, "config": None,
               "state_mtime":  None, "rate_mtime": None, "state": None}

def load_config():
    try:
        mtime = os.path.getmtime(CONFIG_FILE)
        if mtime == _file_cache["config_mtime"] and _file_cache["config"] is not None:
            return _file_cache["config"]
        with open(CONFIG_FILE) as f:
            result = {**DEFAULT_CONFIG, **json.load(f)}
        _file_cache["config_mtime"] = mtime
        _file_cache["config"] = result
        return result
    except FileNotFoundError:
        return DEFAULT_CONFIG.copy()
    except Exception as e:
        _log(f"config.json unreadable, using defaults: {e}")
        return DEFAULT_CONFIG.copy()

def save_config(updates):
    """Merge `updates` into config.json; keys not given are left as they are."""
    try:
        config_store.update(CONFIG_FILE, lambda cfg: cfg.update(updates))
        _file_cache["config_mtime"] = None  # force reload on next tick
    except Exception as e:
        _log(f"settings not saved: {e}")

RATE_FILE = os.path.join(BASE_DIR, "rate_state.json")

def load_state():
    path = _local_state_path()
    try:
        s_mtime = os.path.getmtime(path)
    except Exception:
        s_mtime = None
    try:
        r_mtime = os.path.getmtime(RATE_FILE)
    except Exception:
        r_mtime = None

    if (s_mtime is not None and s_mtime == _file_cache["state_mtime"] and
            r_mtime is not None and r_mtime == _file_cache["rate_mtime"] and
            _file_cache["state"] is not None):
        return _file_cache["state"]

    try:
        with open(path) as f:
            state = json.load(f)
    except Exception:
        state = {"tokens_used": 0, "tokens_left": None, "last_updated": None}
    try:
        with open(RATE_FILE) as f:
            state.update(json.load(f))   # merge rate data on top — no race, separate files
    except FileNotFoundError:
        pass
    except Exception as e:
        _log(f"rate_state.json unreadable: {e}")

    _file_cache["state_mtime"] = s_mtime
    _file_cache["rate_mtime"]  = r_mtime
    _file_cache["state"]       = state
    return state

# ─── Remote Gist Fetch ───────────────────────────────────────────────────────

_remote_cache = {
    "last_fetch":     0.0,
    "device_buckets": {},  # {"2024-01-01": {"Work Mac": 12000, "Windows": 3000}, ...}
    "device_names":   {},  # {hostname: label}
}
_remote_lock = threading.Lock()

def _gist_get_headers(pat):
    return {
        "Authorization": f"token {pat}",
        "Accept":        "application/vnd.github+json",
        "User-Agent":    "claude-token-tracker/1.0",
    }

def _gist_urlopen(req, timeout=GIST_TIMEOUT):
    return urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX)

def _search_registry_gist(pat):
    """Search the user's gists for the shared registry file. Returns gist_id or ''."""
    req = urllib.request.Request(
        "https://api.github.com/gists?per_page=100",
        headers=_gist_get_headers(pat),
    )
    try:
        with _gist_urlopen(req) as resp:
            for g in json.loads(resp.read()):
                if REGISTRY_FILENAME in g.get("files", {}):
                    return g["id"]
    except Exception as e:
        _log(f"registry search failed: {e}")
    return ""

def _read_registry(registry_gist_id, pat):
    """Read the registry Gist. Returns {hostname: gist_id} map."""
    url = f"https://api.github.com/gists/{registry_gist_id}"
    req = urllib.request.Request(url, headers=_gist_get_headers(pat))
    try:
        with _gist_urlopen(req) as resp:
            data     = json.loads(resp.read())
            raw      = data["files"].get(REGISTRY_FILENAME, {}).get("content", "{}")
            registry = json.loads(raw)
            return {
                hostname: entry.get("gist_id", "")
                for hostname, entry in registry.get("devices", {}).items()
            }
    except Exception as e:
        _log(f"registry read failed: {e}")
        return {}

def _fetch_remote_gists():
    """Discover all devices via Registry Gist, fetch their state, update _remote_cache."""
    config = load_config()
    pat    = config.get("github_pat", "").strip()
    labels = config.get("devices", {})

    if not pat:
        with _remote_lock:
            _remote_cache["last_fetch"] = time.time()
        return

    # Find registry Gist (use cached ID, else search)
    registry_gist_id = config.get("registry_gist_id", "")
    if not registry_gist_id:
        registry_gist_id = _search_registry_gist(pat)

    if not registry_gist_id:
        with _remote_lock:
            _remote_cache["last_fetch"] = time.time()
        return

    # Read device→gist_id map from registry
    device_gist_map = _read_registry(registry_gist_id, pat)

    merged = {}
    names  = {}

    for hostname, gist_id in device_gist_map.items():
        if hostname == _LOCAL_HOSTNAME or not gist_id:
            continue
        label    = labels.get(hostname, hostname)
        filename = f"state_{hostname}.json"
        url      = f"https://api.github.com/gists/{gist_id}"
        req      = urllib.request.Request(url, headers=_gist_get_headers(pat))
        try:
            with _gist_urlopen(req) as resp:
                data    = json.loads(resp.read())
                content = data.get("files", {}).get(filename, {}).get("content", "")
                if content:
                    remote_state = json.loads(content)
                    daily        = remote_state.get("daily_buckets", {})
                    for day, tok in daily.items():
                        if isinstance(tok, (int, float)) and tok > 0:
                            merged.setdefault(day, {})[label] = int(tok)
                    names[hostname] = label
        except Exception as e:
            _log(f"could not fetch usage for {label}: {e}")

    with _remote_lock:
        _remote_cache["last_fetch"]     = time.time()
        _remote_cache["device_buckets"] = merged
        _remote_cache["device_names"]   = names

def _maybe_refresh_remote():
    """Trigger a background refresh if >5 minutes have elapsed since last fetch."""
    with _remote_lock:
        last = _remote_cache["last_fetch"]
    if time.time() - last > REMOTE_REFRESH:
        threading.Thread(target=_fetch_remote_gists, daemon=True).start()

def _get_device_buckets(local_state, config):
    """Merge local device daily_buckets with remote cached data."""
    local_label = config.get("devices", {}).get(_LOCAL_HOSTNAME, _LOCAL_HOSTNAME)
    local_daily = local_state.get("daily_buckets", {})

    device_buckets = {}
    for day, tok in local_daily.items():
        if isinstance(tok, (int, float)) and tok > 0:
            device_buckets.setdefault(day, {})[local_label] = int(tok)

    if not config.get("multi_user", False):
        return device_buckets

    _maybe_refresh_remote()
    with _remote_lock:
        remote_db = dict(_remote_cache["device_buckets"])

    for day, dev_dict in remote_db.items():
        for dev_label, tok in dev_dict.items():
            if dev_label != local_label:
                device_buckets.setdefault(day, {})[dev_label] = tok

    return device_buckets

def _get_device_names(config):
    local_label = config.get("devices", {}).get(_LOCAL_HOSTNAME, _LOCAL_HOSTNAME)
    names = {_LOCAL_HOSTNAME: local_label}
    with _remote_lock:
        names.update(_remote_cache["device_names"])
    return names

# ─── Activity Ring Icon ──────────────────────────────────────────────────────

_pulse_bright = [True]   # kept for compat

def _make_ring_icon(pct, warn_at, stop_at):
    """44×44 activity ring drawn with AppKit (native anti-alias) or PIL fallback."""
    if HAS_APPKIT:
        return _make_ring_appkit(pct, warn_at, stop_at)
    return _make_ring_pil(pct, warn_at, stop_at)


def _make_ring_appkit(pct, warn_at, stop_at):
    """Native macOS NSBezierPath rendering — smooth, round caps, no jaggies."""
    S = 44.0
    img = NSImage.alloc().initWithSize_((S, S))
    img.lockFocus()

    NSColor.clearColor().set()
    NSBezierPath.fillRect_(((0, 0), (S, S)))

    cx = cy = S / 2.0
    outer_r = S * 0.42
    lw = outer_r * 0.22
    r  = outer_r - lw / 2.0

    if pct < warn_at:
        fg    = NSColor.colorWithWhite_alpha_(1.0, 0.85)
        track = NSColor.colorWithWhite_alpha_(1.0, 0.15)
    elif pct >= stop_at:
        fg    = NSColor.colorWithRed_green_blue_alpha_(248/255., 81/255.,  73/255., 0.9)
        track = NSColor.colorWithRed_green_blue_alpha_(248/255., 81/255.,  73/255., 0.15)
    else:
        fg    = NSColor.colorWithRed_green_blue_alpha_(251/255., 191/255., 36/255., 0.9)
        track = NSColor.colorWithRed_green_blue_alpha_(251/255., 191/255., 36/255., 0.15)

    t = NSBezierPath.bezierPath()
    t.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_(
        (cx, cy), r, 0, 360)
    t.setLineWidth_(lw)
    track.setStroke()
    t.stroke()

    if pct > 0:
        sweep = 360.0 * pct / 100.0
        p = NSBezierPath.bezierPath()
        p.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise_(
            (cx, cy), r, 90.0, 90.0 - sweep, True)
        p.setLineWidth_(lw)
        p.setLineCapStyle_(1)
        fg.setStroke()
        p.stroke()

    img.unlockFocus()

    tiff   = img.TIFFRepresentation()
    bitmap = NSBitmapImageRep.imageRepWithData_(tiff)
    png    = bitmap.representationUsingType_properties_(4, None)
    pil    = Image.open(_io.BytesIO(bytes(png))).convert("RGBA")
    return pil, False


def _make_ring_pil(pct, warn_at, stop_at):
    """PIL fallback with 8× supersampling."""
    S, SCALE = 44, 8
    SS = S * SCALE
    cx = cy = SS // 2
    outer_r = SS * 0.42
    lw = max(1, int(outer_r * 0.22))
    r  = outer_r - lw / 2

    if pct < warn_at:
        fg, track = (255,255,255,220), (255,255,255,38)
    elif pct >= stop_at:
        fg, track = (248,81,73,230), (248,81,73,50)
    else:
        fg, track = (251,191,36,230), (251,191,36,50)

    hi   = Image.new("RGBA", (SS, SS), (0,0,0,0))
    draw = ImageDraw.Draw(hi)
    bbox = [cx-r, cy-r, cx+r, cy+r]
    draw.arc(bbox, 0, 360, fill=track, width=lw)
    if pct > 0:
        sweep = 360.0 * pct / 100.0
        draw.arc(bbox, -90, -90+sweep, fill=fg, width=lw)
        cr = lw // 2
        for deg in (-90, -90+sweep):
            a = _math.radians(deg)
            px, py = cx + r*_math.cos(a), cy + r*_math.sin(a)
            draw.ellipse([px-cr, py-cr, px+cr, py+cr], fill=fg)
    return hi.resize((S, S), Image.LANCZOS), False


ICON_SLOT  = [os.path.join(BASE_DIR, "_icon_a.png"),
              os.path.join(BASE_DIR, "_icon_b.png")]
_icon_flip = [0]

def _write_icon(pct, warn_at, stop_at):
    if not HAS_PIL:
        return None, False
    img, use_template = _make_ring_icon(pct, warn_at, stop_at)
    idx  = _icon_flip[0]
    path = ICON_SLOT[idx]
    _icon_flip[0] = 1 - idx
    img.save(path, "PNG")
    return path, use_template


# ─── Dashboard page ──────────────────────────────────────────────────────────

with open(os.path.join(BASE_DIR, "dashboard.html"), encoding="utf-8") as _page:
    SETTINGS_HTML = _page.read()

# ─── HTTP Server ─────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def _is_local(self):
        """Only the dashboard itself may call the API: /api/config includes the GitHub
        token. Rejects other websites (Origin) and DNS rebinding (Host)."""
        port   = self.server.server_address[1]
        hosts  = {f"localhost:{port}", f"127.0.0.1:{port}"}
        origin = self.headers.get("Origin")
        if self.headers.get("Host") in hosts and (
                origin is None or origin in {f"http://{h}" for h in hosts}):
            return True
        self.send_response(403); self.end_headers()
        return False

    def do_GET(self):
        if not self._is_local():
            return
        if admin_web.handle(self):
            return
        if self.path == "/":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(admin_web.inject(SETTINGS_HTML).encode())
            return
        elif self.path == "/api/state":
            state  = load_state()
            config = load_config()
            state["device_buckets"] = _get_device_buckets(state, config)
            state["device_names"]   = _get_device_names(config)
            self._json(state)
        elif self.path == "/api/config":
            self._json(load_config())
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        if not self._is_local():
            return
        if admin_web.handle(self):
            return
        if self.path == "/api/config":
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            try:
                data = json.loads(body)
                warn = int(data["warn_at"])
                stop = int(data["stop_at"])
                if not (0 < warn < stop <= 100):
                    self.send_response(400); self.end_headers(); return
                # Graphs group usage by label, so two devices can't share one.
                if admin_web.has_duplicates(dict(data.get("devices", {})).values()):
                    self._respond(409, "application/json",
                                  json.dumps({"error": admin_web.NAME_TAKEN}).encode())
                    return

                # gists and registry_gist_id belong to hook.py, so they aren't listed
                # here and save_config leaves them alone.
                existing = load_config()
                cfg = {
                    "warn_at":    warn,
                    "stop_at":    stop,
                    "limit_h5":   int(data.get("limit_h5", POST_FALLBACK_LIMITS["limit_h5"])),
                    "limit_h24":  int(data.get("limit_h24", POST_FALLBACK_LIMITS["limit_h24"])),
                    "limit_d7":   int(data.get("limit_d7", POST_FALLBACK_LIMITS["limit_d7"])),
                    "limit_d30":  int(data.get("limit_d30", POST_FALLBACK_LIMITS["limit_d30"])),
                    "github_pat": str(data.get("github_pat", existing.get("github_pat", ""))),
                    "devices":    dict(data.get("devices",   existing.get("devices", {}))),
                    "multi_user":       bool(data.get("multi_user", existing.get("multi_user", False))),
                }
                save_config(cfg)
                # Invalidate remote cache so new PAT/labels take effect promptly
                with _remote_lock:
                    _remote_cache["last_fetch"] = 0.0
                self._respond(200, "application/json", b'{"ok":true}')
            except Exception:
                self.send_response(400); self.end_headers()
        elif self.path == "/api/reset":
            sf = _local_state_path()
            with open(sf, "w") as f:
                json.dump({"tokens_used": 0, "windows": {}, "last_updated": None}, f, indent=2)
            with open(RATE_FILE, "w") as f:
                json.dump({}, f, indent=2)
            self._respond(200, "application/json", b'{"ok":true}')
        elif self.path == "/api/quit":
            self._respond(200, "application/json", b'{"ok":true}')
            import threading as _t
            _t.Thread(target=rumps.quit_application, daemon=True).start()
        else:
            self.send_response(404); self.end_headers()

    def _respond(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj):
        self._respond(200, "application/json", json.dumps(obj).encode())

    def log_message(self, *_):
        pass

# ─── Menu Bar App ────────────────────────────────────────────────────────────

class TrackerApp(rumps.App):
    def __init__(self):
        super().__init__("⟳", quit_button=None)
        self._usage_item   = rumps.MenuItem("Usage: loading…")
        self._updated_item = rumps.MenuItem("Updated: —")
        self.menu = [
            rumps.MenuItem("⚡ Open Dashboard", callback=self._open_settings),
            None,
            self._usage_item,
            self._updated_item,
            None,
            rumps.MenuItem("Quit", callback=rumps.quit_application),
        ]
        self._last_pct      = -1.0
        self._in_danger     = False
        self._warn          = DEFAULT_CONFIG["warn_at"]
        self._stop          = DEFAULT_CONFIG["stop_at"]
        self._last_resets_at = None
        self.icon        = None
        self.template    = True
        self._start_server()
        rumps.Timer(self._tick, 3).start()
        self._tick(None)

    def _start_server(self):
        srv = HTTPServer(("localhost", PORT), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

    def _sync_shared_limits(self, config, state):
        """Same Claude account on several devices: the official 7-day % covers ALL
        devices, so back-calculate limits from combined tokens (local rolling d7 +
        other devices' last 7 daily buckets). statusline_hook only sees local tokens."""
        if not config.get("multi_user"):
            return config
        pct = state.get("seven_day_pct")
        local_d7 = (state.get("windows") or {}).get("d7", 0)
        if not pct or pct <= 2 or not local_d7:
            return config
        db = _get_device_buckets(state, config)
        resets_at = state.get("seven_day_resets_at")
        if resets_at:
            # Count only days inside the current billing window, from every device.
            start = datetime.fromtimestamp(resets_at - WEEK_SECONDS).strftime("%Y-%m-%d")
            days = [d for d in db if d >= start]
        else:
            days = sorted(db)[-7:]
        combined = sum(sum(db[d].values()) for d in days)
        if not combined:
            return config
        limit_d7 = round(combined / (pct / 100))
        old = config.get("limit_d7") or 0
        if old and abs(limit_d7 - old) / old < MIN_LIMIT_DRIFT:
            return config
        limits = {"limit_d7": limit_d7, "limit_h24": round(limit_d7 / 7),
                  "limit_d30": round(limit_d7 * 30 / 7)}
        config.update(limits)
        save_config(limits)  # only these keys: `config` may be out of date by now
        return config

    def _tick(self, _):
        config = load_config()
        state  = load_state()
        config = self._sync_shared_limits(config, state)
        warn   = config.get("warn_at", 50)
        stop   = config.get("stop_at", 60)

        official_pct = state.get("official_pct")
        resets_at    = state.get("resets_at")
        now_ts       = datetime.now(timezone.utc).timestamp()

        new_window = (resets_at is not None and
                      self._last_resets_at is not None and
                      resets_at != self._last_resets_at)
        if resets_at is not None:
            self._last_resets_at = resets_at

        reset_expired = bool(resets_at and now_ts > resets_at)

        # Priority: window expiry first, then official Anthropic %, then JSONL fallback.
        # official_pct == 0.0 is a valid reading (fresh billing window) — not "no data".
        if reset_expired or new_window:
            pct          = 0.0
            total        = config.get("limit_h5", DEFAULT_CONFIG["limit_h5"])
            used         = 0
            has_official = False
        elif official_pct is not None:
            pct          = min(100.0, float(official_pct))
            total        = 100
            used         = pct
            has_official = True
        else:
            total        = config.get("limit_h5", DEFAULT_CONFIG["limit_h5"])
            used         = (state.get("windows", {}).get("h5") or state.get("tokens_used") or 0)
            pct          = min(100.0, used / total * 100) if total else 0.0
            has_official = False

        self._in_danger = pct >= stop
        if pct != self._last_pct or warn != self._warn or stop != self._stop:
            icon_path, use_template = _write_icon(pct, warn, stop)
            if icon_path:
                self.icon     = icon_path
                self.template = use_template
                if pct >= stop:
                    self.title = f"{pct:.0f}% ⛔"
                elif pct >= warn:
                    self.title = f"{pct:.0f}% ⚠"
                else:
                    self.title = f"{pct:.0f}%"
            else:
                filled = round(pct / 100 * 10)
                bar    = "█" * filled + "░" * (10 - filled)
                suffix = " ⛔" if pct >= stop else (" ⚠" if pct >= warn else "")
                self.title = f"▕{bar}▏{pct:.0f}%{suffix}"
        if has_official:
            tok_used = (state.get("windows", {}).get("h5") or state.get("tokens_used") or 0)
            self._usage_item.title = f"5h: {pct:.1f}%  ({tok_used:,} tokens)"
        else:
            self._usage_item.title = f"Used: {used:,} / {total:,}  ({pct:.1f}%)"
        stamps = []
        for key in ("last_updated", "updated_at"):   # token scan / official-% reading
            try:
                stamps.append(datetime.fromisoformat(state[key]).timestamp())
            except Exception:
                pass
        if stamps:
            mins = max(0, int((now_ts - max(stamps)) // 60))
            ago  = "just now" if mins < 1 else (f"{mins} min ago" if mins < 60 else f"{mins // 60}h {mins % 60}m ago")
            self._updated_item.title = f"Updated {ago}"

        actual_used  = state.get("windows", {}).get("h5") or state.get("tokens_used") or 0
        actual_limit = config.get("limit_h5", DEFAULT_CONFIG["limit_h5"])
        if 0 <= self._last_pct < warn <= pct:
            subprocess.Popen(["afplay", "/System/Library/Sounds/Glass.aiff"])
            rumps.notification(
                "⚡ Token Warning",
                f"Reached {warn}% of 5-hour budget",
                f"Used {actual_used:,} of {actual_limit:,} tokens"
            )
        if 0 <= self._last_pct < stop <= pct:
            subprocess.Popen(["afplay", "/System/Library/Sounds/Basso.aiff"])
            rumps.notification(
                "🛑 Reserve Budget Engaged",
                f"Exceeded {stop}% — {100 - stop}% reserve remaining",
                f"Used {actual_used:,} of {actual_limit:,} tokens"
            )

        self._warn     = warn
        self._stop     = stop
        self._last_pct = pct

    def _pulse_tick(self, _):
        if not self._in_danger:
            return
        _pulse_bright[0] = not _pulse_bright[0]
        icon_path, use_template = _write_icon(
            self._last_pct,
            self._warn,
            self._stop,
        )
        if icon_path:
            self.icon     = icon_path
            self.template = use_template

    def _open_settings(self, _):
        subprocess.Popen(["open", f"http://localhost:{PORT}"])

    def _reset(self, _):
        sf = _local_state_path()
        with open(sf, "w") as f:
            json.dump({"tokens_used": 0, "tokens_left": None,
                       "last_updated": None}, f, indent=2)
        self._last_pct = -1.0
        self._tick(None)


if __name__ == "__main__":
    if not os.path.exists(CONFIG_FILE):
        save_config(DEFAULT_CONFIG)
    # Menu bar only: no Python icon in the Dock.
    from AppKit import NSApplication, NSApplicationActivationPolicyAccessory
    NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    TrackerApp().run()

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
    except Exception:
        return DEFAULT_CONFIG.copy()

def save_config(updates):
    """Merge `updates` into config.json; keys not given are left as they are."""
    try:
        config_store.update(CONFIG_FILE, lambda cfg: cfg.update(updates))
        _file_cache["config_mtime"] = None  # force reload on next tick
    except Exception:
        pass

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
    except Exception:
        pass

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

def _gist_urlopen(req, timeout=10):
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
    except Exception:
        pass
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
    except Exception:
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
        except Exception:
            pass

    with _remote_lock:
        _remote_cache["last_fetch"]     = time.time()
        _remote_cache["device_buckets"] = merged
        _remote_cache["device_names"]   = names

def _maybe_refresh_remote():
    """Trigger a background refresh if >5 minutes have elapsed since last fetch."""
    with _remote_lock:
        last = _remote_cache["last_fetch"]
    if time.time() - last > 300:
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


# ─── Settings HTML ───────────────────────────────────────────────────────────

SETTINGS_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Claude Token Tracker</title>
<link id="favicon" rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Ccircle cx='16' cy='16' r='11' fill='none' stroke='%23ffffff26' stroke-width='4'/%3E%3Ccircle cx='16' cy='16' r='11' fill='none' stroke='%233fb950' stroke-width='4' stroke-linecap='round' stroke-dasharray='45 69.1' stroke-dashoffset='0' transform='rotate(-90 16 16)'/%3E%3C/svg%3E">
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#0d1117;color:#e6edf3;min-height:100vh;display:flex;align-items:flex-start;justify-content:center;padding:32px 16px}
.wrap{width:100%;max-width:620px}
h1{font-size:1.4rem;font-weight:700;color:#fff;margin-bottom:4px}
.sub{color:#7d8590;font-size:.85rem;margin-bottom:28px}

.card{background:#161b22;border:1px solid #30363d;border-radius:12px;padding:24px;margin-bottom:20px}
.section-title{font-size:.95rem;font-weight:600;color:#fff;margin-bottom:18px}

/* window rows */
.win-row{display:grid;grid-template-columns:90px 1fr 70px 110px;align-items:center;gap:10px;margin-bottom:14px}
.win-label{font-size:.8rem;font-weight:600;color:#c9d1d9}
.win-track{height:8px;background:#21262d;border-radius:4px;overflow:hidden;position:relative}
.win-fill{height:100%;border-radius:4px;transition:width .5s ease,background .3s}
.win-fill.safe{background:linear-gradient(90deg,#238636,#3fb950)}
.win-fill.warn{background:linear-gradient(90deg,#9e6a03,#d29922)}
.win-fill.danger{background:linear-gradient(90deg,#da3633,#f85149)}
.win-fill.est-safe{background:linear-gradient(90deg,#1a4d2a,#2d6e3a);opacity:.75}
.win-fill.est-warn{background:linear-gradient(90deg,#5c3e00,#8a5a00);opacity:.75}
.win-fill.est-danger{background:linear-gradient(90deg,#7a1f1d,#a83330);opacity:.75}
.est-label{font-size:.6rem;color:#484f58;font-style:italic;margin-left:3px}
.win-pct{font-size:.85rem;font-weight:700;text-align:right}
.win-pct.safe{color:#3fb950}.win-pct.warn{color:#d29922}.win-pct.danger{color:#f85149}
.win-tokens{font-size:.68rem;color:#484f58;text-align:right}
.win-sublabel{font-size:.6rem;color:#484f58;font-weight:400;display:block;margin-top:1px}

/* primary display */
.primary{display:flex;align-items:center;gap:16px;margin-bottom:20px}
.big-pct{font-size:3rem;font-weight:800;line-height:1}
.big-pct.safe{color:#3fb950}.big-pct.warn{color:#d29922}.big-pct.danger{color:#f85149}
.primary-info{flex:1}
.p-window{font-size:.75rem;text-transform:uppercase;letter-spacing:.06em;color:#7d8590;margin-bottom:2px}
.p-detail{font-size:.8rem;color:#8b949e}
.badge{font-size:.65rem;padding:3px 9px;border-radius:20px;font-weight:700;display:inline-block;margin-top:4px}
.badge.safe{background:rgba(63,185,80,.12);color:#3fb950;border:1px solid rgba(63,185,80,.25)}
.badge.warn{background:rgba(210,153,34,.12);color:#d29922;border:1px solid rgba(210,153,34,.25)}
.badge.danger{background:rgba(248,81,73,.12);color:#f85149;border:1px solid rgba(248,81,73,.25)}

/* threshold markers on primary bar */
.track{position:relative;height:12px;background:#21262d;border-radius:6px;overflow:visible;margin-top:28px;margin-bottom:8px}
.fill{height:100%;border-radius:6px;transition:width .5s ease,background .3s;z-index:1}
.fill.safe{background:linear-gradient(90deg,#238636,#3fb950)}
.fill.warn{background:linear-gradient(90deg,#9e6a03,#d29922)}
.fill.danger{background:linear-gradient(90deg,#da3633,#f85149)}
.mpin{position:absolute;top:-4px;width:2px;height:20px;border-radius:1px;z-index:2;transform:translateX(-50%)}
.mpin.w{background:#d29922}.mpin.s{background:#f85149}
.mtip{position:absolute;top:-16px;transform:translateX(-50%);font-size:.58rem;white-space:nowrap;font-weight:600}
.mtip.w{color:#d29922}.mtip.s{color:#f85149}

.u-time{font-size:.68rem;color:#484f58;text-align:right;margin-top:4px}

/* settings */
hr{border:none;border-top:1px solid #21262d;margin:20px 0}
.field{margin-bottom:22px}
.field-top{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px}
.field-name{font-size:.85rem;color:#c9d1d9;font-weight:500}
.pill{font-size:.6rem;padding:2px 7px;border-radius:10px;font-weight:700;margin-left:6px;vertical-align:middle}
.pill.w{background:rgba(210,153,34,.15);color:#d29922;border:1px solid rgba(210,153,34,.3)}
.pill.s{background:rgba(248,81,73,.15);color:#f85149;border:1px solid rgba(248,81,73,.3)}
.field-val{font-size:1rem;font-weight:800;color:#fff}
.field-desc{font-size:.7rem;color:#484f58;margin-top:4px}
.slider-row{display:flex;align-items:center;gap:10px}
input[type=range]{-webkit-appearance:none;flex:1;height:5px;border-radius:3px;outline:none;cursor:pointer;background:#21262d}
input[type=range].ws::-webkit-slider-thumb{-webkit-appearance:none;width:17px;height:17px;border-radius:50%;background:#d29922;cursor:pointer}
input[type=range].ss::-webkit-slider-thumb{-webkit-appearance:none;width:17px;height:17px;border-radius:50%;background:#f85149;cursor:pointer}
.num-in{width:62px;text-align:center;padding:4px 6px;background:#0d1117;border:1px solid #30363d;border-radius:6px;color:#fff;font-size:.85rem;font-weight:700}
.num-in:focus{outline:none;border-color:#58a6ff}
.limits-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.lim-field label{display:block;font-size:.72rem;color:#7d8590;margin-bottom:4px}
.lim-in{width:100%;padding:7px 10px;background:#0d1117;border:1px solid #30363d;border-radius:6px;color:#fff;font-size:.85rem}
.lim-in:focus{outline:none;border-color:#58a6ff}
.vmsg{font-size:.7rem;margin-top:4px;display:none}
.vmsg.err{color:#f85149;display:block}.vmsg.hint{color:#d29922;display:block}
/* multi-device toggle switch */
.tog-sw{position:relative;display:inline-block;width:40px;height:22px;flex-shrink:0}
.tog-sw input{opacity:0;width:0;height:0}
.tog-track{position:absolute;cursor:pointer;inset:0;background:#21262d;border:1px solid #30363d;border-radius:11px;transition:.2s}
.tog-track:before{position:absolute;content:"";height:16px;width:16px;left:2px;bottom:2px;background:#484f58;border-radius:50%;transition:.2s}
input:checked + .tog-track{background:#1f6feb;border-color:#388bfd}
input:checked + .tog-track:before{transform:translateX(18px);background:#fff}
.btn-save{width:100%;padding:11px;background:#238636;color:#fff;border:none;border-radius:8px;font-size:.9rem;font-weight:600;cursor:pointer;transition:background .2s;margin-top:4px}
.btn-save:hover{background:#2ea043}.btn-save.ok{background:#1f6feb}
.save-msg{text-align:center;font-size:.75rem;height:18px;margin-top:5px;color:#3fb950}
.refresh-dot{display:inline-block;width:6px;height:6px;border-radius:50%;background:#3fb950;margin-right:5px;animation:pulse 2s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.3}}

/* dual graph cards */
.two-graphs{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:20px}
.graph-card{background:#161b22;border:1px solid #30363d;border-radius:12px;padding:16px}
.gc-label{font-size:.62rem;font-weight:600;color:#8b949e;text-transform:uppercase;letter-spacing:.07em;margin-bottom:3px}
.gc-val{font-size:1.4rem;font-weight:800;line-height:1;margin-bottom:1px}
.gc-sub{font-size:.6rem;color:#8b949e;margin-bottom:10px}
.gc-callout{font-size:.62rem;min-height:20px;margin-bottom:7px;transition:opacity .15s;line-height:1.5}
.g-svg{width:100%;display:block;overflow:visible;cursor:crosshair}
.g-xlabels{display:grid;grid-template-columns:repeat(7,1fr);margin-top:5px}
.g-xlabels span{font-size:.5rem;color:#484f58;text-align:center;line-height:1.3}
.g-xlabels span.g-hl{color:#e6edf3;font-weight:700}
.g-xlabels span.g-today{color:#58a6ff;font-weight:700}
.g-legend{margin-top:6px;min-height:14px;display:flex;flex-wrap:wrap;gap:4px}
</style>
</head>
<body>
<div class="wrap">
  <h1>🤖 Claude Token Tracker</h1>
  <p class="sub"><span class="refresh-dot"></span>Auto-refreshes every 15s</p>
  <!-- Admin -->

  <!-- Primary (5-hour) card -->
  <div class="card">
    <div class="primary">
      <div class="big-pct safe" id="big-pct">—</div>
      <div class="primary-info">
        <div class="p-window">5-Hour Window</div>
        <div class="p-detail" id="p-detail">— / — tokens</div>
        <div class="badge safe" id="p-badge">Safe</div>
        <div style="font-size:.7rem;color:#484f58;margin-top:4px" id="p-reset">Resets: —</div>
      </div>
    </div>
    <div class="track">
      <div class="fill safe" id="h5-fill" style="width:0%"></div>
      <div id="markers"></div>
    </div>
    <div class="u-time" id="upd-time">Last updated: —</div>
  </div>

  <!-- All windows -->
  <div class="card">
    <div class="section-title">📊 All Windows</div>
    <div class="win-row" style="margin-bottom:4px">
      <div style="font-size:.68rem;color:#484f58">Window</div>
      <div style="font-size:.68rem;color:#484f58">Usage</div>
      <div style="font-size:.68rem;color:#484f58;text-align:right">%</div>
      <div style="font-size:.68rem;color:#484f58;text-align:right">Used / Limit</div>
    </div>
    <div class="win-row" id="row-h5">
      <div class="win-label">5 Hours<span class="win-sublabel" id="h5-reset">—</span></div>
      <div class="win-track"><div class="win-fill safe" id="bar-h5" style="width:0%"></div></div>
      <div class="win-pct safe" id="pct-h5">—</div>
      <div class="win-tokens" id="tok-h5">—</div>
    </div>
    <div class="win-row" id="row-h24">
      <div class="win-label">24 Hours<span class="est-label">est.</span></div>
      <div class="win-track"><div class="win-fill est-safe" id="bar-h24" style="width:0%"></div></div>
      <div class="win-pct safe" id="pct-h24">—</div>
      <div class="win-tokens" id="tok-h24">—</div>
    </div>
    <div class="win-row" id="row-d7">
      <div class="win-label">7 Days<span class="win-sublabel" id="d7-range">—</span></div>
      <div class="win-track"><div class="win-fill safe" id="bar-d7" style="width:0%"></div></div>
      <div class="win-pct safe" id="pct-d7">—</div>
      <div class="win-tokens" id="tok-d7">—</div>
    </div>
    <div class="win-row" id="row-d30">
      <div class="win-label">30 Days<span class="est-label">est.</span></div>
      <div class="win-track"><div class="win-fill est-safe" id="bar-d30" style="width:0%"></div></div>
      <div class="win-pct safe" id="pct-d30">—</div>
      <div class="win-tokens" id="tok-d30">—</div>
    </div>
  </div>

  <!-- Dual graph cards -->
  <div class="two-graphs">
    <div class="graph-card">
      <div class="gc-label">Daily Usage</div>
      <div class="gc-val safe" id="g1-peak">—</div>
      <div class="gc-sub">peak this week</div>
      <div class="gc-callout" id="g1-callout" style="opacity:0">
        <span id="g1-day" style="color:#8b949e"></span><br>
        <span id="g1-val" style="font-weight:700"></span>
      </div>
      <svg class="g-svg" id="g-svg1" height="150" viewBox="0 0 240 150" preserveAspectRatio="none"></svg>
      <div class="g-xlabels" id="g-xl1"></div>
      <div class="g-legend" id="g-legend1"></div>
    </div>
    <div class="graph-card">
      <div class="gc-label">7-Day Burn</div>
      <div class="gc-val safe" id="g2-pct">—</div>
      <div class="gc-sub">of limit reached</div>
      <div class="gc-callout" id="g2-callout" style="opacity:0">
        <span id="g2-day" style="color:#8b949e"></span><br>
        <span id="g2-val" style="font-weight:700"></span>
      </div>
      <svg class="g-svg" id="g-svg2" height="150" viewBox="-22 0 262 150" preserveAspectRatio="none"></svg>
      <div class="g-xlabels" id="g-xl2"></div>
      <div class="g-legend" id="g-legend2"></div>
    </div>
  </div>

  <!-- Settings card -->
  <div class="card">
    <div class="section-title">⚙️ Thresholds</div>

    <div class="field">
      <div class="field-top">
        <div class="field-name">Warning <span class="pill w">BEEP</span></div>
        <div class="field-val" id="warn-disp">50%</div>
      </div>
      <div class="slider-row">
        <input type="range" id="ws" class="ws" min="10" max="90" value="50" oninput="onWarn(this.value)">
        <input type="number" id="wi" class="num-in" min="10" max="90" value="50" oninput="onWarn(this.value)">
      </div>
      <div class="field-desc">Applies to the 5-hour window (menu bar icon)</div>
      <div class="vmsg" id="wmsg"></div>
    </div>

    <div class="field">
      <div class="field-top">
        <div class="field-name">Stop <span class="pill s">ALERT</span></div>
        <div class="field-val" id="stop-disp">60%</div>
      </div>
      <div class="slider-row">
        <input type="range" id="ss" class="ss" min="20" max="99" value="60" oninput="onStop(this.value)">
        <input type="number" id="si" class="num-in" min="20" max="99" value="60" oninput="onStop(this.value)">
      </div>
      <div class="vmsg" id="smsg"></div>
    </div>

    <hr>
    <div class="section-title" style="margin-bottom:12px">📐 Window Limits</div>
    <div class="field-desc" style="margin-bottom:12px">Set to match your plan. Check <code style="background:#21262d;padding:1px 5px;border-radius:3px">/usage</code> in Claude Code for your actual limits.</div>
    <div class="limits-grid">
      <div class="lim-field">
        <label>5-Hour limit</label>
        <input type="number" id="lh5"  class="lim-in" value="900000"   step="100000" oninput="onLim('h5',this.value)">
      </div>
      <div class="lim-field">
        <label>24-Hour limit</label>
        <input type="number" id="lh24" class="lim-in" value="2000000"  step="500000" oninput="onLim('h24',this.value)">
      </div>
      <div class="lim-field">
        <label>7-Day limit</label>
        <input type="number" id="ld7"  class="lim-in" value="10000000" step="1000000" oninput="onLim('d7',this.value)">
      </div>
      <div class="lim-field">
        <label>30-Day limit</label>
        <input type="number" id="ld30" class="lim-in" value="35000000" step="5000000" oninput="onLim('d30',this.value)">
      </div>
    </div>

    <hr>
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px">
      <div>
        <div style="font-size:.95rem;font-weight:600;color:#fff;margin-bottom:2px">🖥 Multi-Device Sync</div>
        <div class="field-desc" style="margin-bottom:0">Track tokens across multiple machines on one Claude account</div>
      </div>
      <label class="tog-sw">
        <input type="checkbox" id="multi-toggle" onchange="onMultiToggle(this.checked)">
        <span class="tog-track"></span>
      </label>
    </div>

    <div id="multiuser-section" style="display:none;margin-top:12px">
      <!-- status bar: visible when configured and details are collapsed -->
      <div id="multiuser-status" style="display:none;display:flex;align-items:center;justify-content:space-between;padding:8px 12px;background:#161b22;border:1px solid #21262d;border-radius:6px">
        <span style="font-size:.8rem;color:#3fb950">✓ Configured</span>
        <button onclick="toggleMultiDetails()" style="padding:3px 10px;background:transparent;color:#8b949e;border:1px solid #30363d;border-radius:5px;font-size:.75rem;cursor:pointer">Edit ▾</button>
      </div>
      <!-- collapsible details -->
      <div id="multiuser-details" style="display:none;margin-top:4px">
        <div class="field-desc" style="margin-bottom:12px">Sync via GitHub Gist. Create a Personal Access Token with <code style="background:#21262d;padding:1px 5px;border-radius:3px">gist</code> scope and paste it below.</div>
        <div class="lim-field" style="margin-bottom:16px">
          <label>Personal Access Token</label>
          <input type="password" id="github-pat" class="lim-in" placeholder="ghp_…" autocomplete="off" oninput="_limDirty=true">
        </div>
        <div id="device-labels-section">
          <div class="field-desc" style="margin-bottom:8px">Device labels (shown in graphs)</div>
          <div id="device-labels-inputs" class="limits-grid" style="margin-bottom:0"></div>
        </div>
        <div style="text-align:right;margin-top:4px">
          <button onclick="toggleMultiDetails()" style="padding:3px 10px;background:transparent;color:#8b949e;border:1px solid #30363d;border-radius:5px;font-size:.75rem;cursor:pointer">Done ▴</button>
        </div>
      </div>
    </div>

    <button class="btn-save" id="save-btn" onclick="doSave()" style="margin-top:20px">Save Settings</button>
    <div class="save-msg" id="save-msg"></div>

    <hr>
    <div style="text-align:right">
      <button onclick="doQuit()" style="padding:7px 14px;background:transparent;color:#484f58;border:1px solid #21262d;border-radius:6px;font-size:.8rem;cursor:pointer">⏻ Quit App</button>
    </div>
  </div>
</div>

<script>
let cfg = {warn_at:50, stop_at:60, limit_h5:900000, limit_h24:2000000, limit_d7:10000000, limit_d30:35000000, github_pat:'', devices:{}, gists:{}, multi_user:false};

function _showMultiSection(on, hasPat){
  const sec     = document.getElementById('multiuser-section');
  const status  = document.getElementById('multiuser-status');
  const details = document.getElementById('multiuser-details');
  if(!sec) return;
  sec.style.display = on ? '' : 'none';
  if(on){
    const expand = !hasPat; // auto-expand on first setup; collapse if already configured
    if(status)  status.style.display  = expand ? 'none' : 'flex';
    if(details) details.style.display = expand ? ''     : 'none';
  }
}
function toggleMultiDetails(){
  const status  = document.getElementById('multiuser-status');
  const details = document.getElementById('multiuser-details');
  const open = details && details.style.display === 'none';
  if(status)  status.style.display  = open ? 'none' : 'flex';
  if(details) details.style.display = open ? ''     : 'none';
}
function onMultiToggle(on){
  cfg.multi_user = on;
  _showMultiSection(on, on ? !!cfg.github_pat : null);
  _limDirty = true;
}
let _limDirty = false;

function updateFavicon(pct, cl){
  const color = {safe:'#3fb950', warn:'#d29922', danger:'#f85149'}[cl] || '#3fb950';
  const circ  = 69.1;
  const arc   = Math.max(0, (pct / 100 * circ)).toFixed(1);
  const svg   = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><circle cx="16" cy="16" r="11" fill="none" stroke="#ffffff26" stroke-width="4"/><circle cx="16" cy="16" r="11" fill="none" stroke="${color}" stroke-width="4" stroke-linecap="round" stroke-dasharray="${arc} ${circ}" stroke-dashoffset="0" transform="rotate(-90 16 16)"/></svg>`;
  document.getElementById('favicon').href = 'data:image/svg+xml,' + encodeURIComponent(svg);
}

// Device names come from config and synced gists: escape them before using innerHTML.
const esc  = s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const fmt  = n => n != null ? Number(n).toLocaleString() : '—';
const fmtK = n => (n == null || isNaN(n)) ? '—' : n >= 1000000 ? (n/1000000).toFixed(1)+'M' : n >= 1000 ? (n/1000).toFixed(0)+'K' : String(n);
const cls  = (p,w,s) => p>=s?'danger':p>=w?'warn':'safe';
const labels = {safe:'Safe 🟢', warn:'Warning 🟡', danger:'Over Limit 🔴'};

function setWin(id, tokens, limit, warn, stop, overridePct=null, isEst=false){
  const pct = overridePct != null ? Math.min(100, overridePct) : (limit ? Math.min(100, tokens/limit*100) : 0);
  const c   = cls(pct, warn, stop);
  document.getElementById('bar-'+id).style.width    = pct+'%';
  document.getElementById('bar-'+id).className      = 'win-fill ' + (isEst ? 'est-'+c : c);
  document.getElementById('pct-'+id).textContent    = pct.toFixed(1)+'%';
  document.getElementById('pct-'+id).className      = 'win-pct '+c;
  document.getElementById('tok-'+id).textContent    = limit ? fmtK(tokens)+' / '+fmtK(limit) : fmtK(tokens);
}

async function refresh(){
  try{
    const [sRes,cRes] = await Promise.all([fetch('/api/state'),fetch('/api/config')]);
    const s = await sRes.json();
    let c = await cRes.json();
    // Don't overwrite settings the user has changed but not saved yet.
    if(_limDirty) ['warn_at','stop_at','limit_h5','limit_h24','limit_d7','limit_d30','multi_user'].forEach(k => c = {...c, [k]: cfg[k]});
    cfg = c;

    const w   = s.windows || {};
    const h5  = w.h5  || 0;
    const lh5 = c.limit_h5  || 900000;
    // Mirror the Python _tick() logic: window expiry takes priority over official_pct.
    // official_pct==0 is a valid fresh-window reading — never fall back to JSONL for it.
    const windowExpired = s.resets_at && (Date.now()/1000 > s.resets_at);
    if(s.stale){ document.getElementById('p-reset').textContent = 'No rate data from Claude Code'; }
    const pct = windowExpired
      ? 0
      : (s.official_pct != null
          ? Math.min(100, s.official_pct)
          : (lh5 ? Math.min(100, h5/lh5*100) : 0));
    const cl  = cls(pct, c.warn_at, c.stop_at);

    updateFavicon(pct, cl);
    document.getElementById('big-pct').textContent  = pct.toFixed(1)+'%';
    document.getElementById('big-pct').className    = 'big-pct '+cl;
    // Token display: derive from official_pct when available so % and count are consistent
    const h5Display = windowExpired ? 0 : (s.official_pct != null ? Math.round(s.official_pct / 100 * lh5) : h5);
    document.getElementById('p-detail').textContent = (s.official_pct != null && !windowExpired) ? fmt(h5Display)+' tokens (Anthropic reported)' : fmt(h5Display)+' / '+fmt(lh5)+' tokens';
    document.getElementById('p-badge').textContent  = labels[cl];
    document.getElementById('p-badge').className    = 'badge '+cl;
    document.getElementById('h5-fill').style.width  = pct+'%';
    document.getElementById('h5-fill').className    = 'fill '+cl;

    const tooClose = (c.stop_at - c.warn_at) < 15;
    document.getElementById('markers').innerHTML =
      `<div class="mpin w" style="left:${c.warn_at}%"></div>
       <div class="mtip w" style="left:${c.warn_at}%;${tooClose?'top:-26px':''}">⚡${c.warn_at}%</div>
       <div class="mpin s" style="left:${c.stop_at}%"></div>
       <div class="mtip s" style="left:${c.stop_at}%;${tooClose?'top:-13px':''}">🛑${c.stop_at}%</div>`;

    setWin('h5', h5Display, lh5, c.warn_at, c.stop_at, windowExpired ? 0 : (s.official_pct ?? null), false);
    setWin('h24', w.h24||0, c.limit_h24, c.warn_at, c.stop_at, s.h24_est_pct   ?? null, true);
    setWin('d7',  w.d7||0,  c.limit_d7,  c.warn_at, c.stop_at, s.seven_day_pct ?? null, false);
    setWin('d30', w.d30||0, c.limit_d30, c.warn_at, c.stop_at, s.d30_est_pct   ?? null, true);

    {
      // Newest of: token scan (last_updated) and official-% reading (updated_at)
      const ts = [s.last_updated, s.updated_at].filter(Boolean).map(x => Date.parse(x)).filter(x => !isNaN(x));
      if(ts.length){
        const mins = Math.max(0, Math.floor((Date.now() - Math.max(...ts)) / 60000));
        const ago  = mins < 1 ? 'just now' : mins < 60 ? mins+' min ago' : Math.floor(mins/60)+'h '+(mins%60)+'m ago';
        document.getElementById('upd-time').textContent = 'Updated '+ago;
      }
    }

    if(s.resets_at){
      const remaining = s.resets_at - Date.now()/1000;
      if(remaining > 0){
        const h = Math.floor(remaining/3600);
        const m = Math.floor((remaining%3600)/60);
        const label = h > 0 ? `resets in ${h}h ${m}m` : `resets in ${m}m`;
        document.getElementById('h5-reset').textContent = label;
        document.getElementById('p-reset').textContent  = 'Resets in ' + (h > 0 ? `${h}h ${m}m` : `${m}m`);
      } else {
        document.getElementById('h5-reset').textContent = 'resetting…';
        document.getElementById('p-reset').textContent  = 'Resetting…';
      }
    }

    if(s.seven_day_resets_at){
      const windowEnd   = s.seven_day_resets_at * 1000;
      const windowStart = windowEnd - 7*24*3600*1000;
      const dayNum      = Math.min(7, Math.max(1, Math.floor((Date.now() - windowStart) / (24*3600*1000)) + 1));
      const resetDate   = new Date(windowEnd);
      const resetLabel  = resetDate.toLocaleDateString('en-US',{month:'short',day:'numeric'});
      document.getElementById('d7-range').textContent = 'Day '+dayNum+'/7 · resets '+resetLabel;
    } else {
      document.getElementById('d7-range').textContent = 'waiting for data…';
    }

    renderGraphs(
      s.device_buckets || null,
      s.daily_buckets  || {},
      c.limit_d7       || 10000000,
      c.warn_at, c.stop_at,
      s.seven_day_resets_at || null,
      s.seven_day_pct ?? null,
      (s.windows && s.windows.d7) || null
    );

    setWarn(c.warn_at, false); setStop(c.stop_at, false);
    if(!_limDirty){
      document.getElementById('lh5').value  = c.limit_h5;
      document.getElementById('lh24').value = c.limit_h24;
      document.getElementById('ld7').value  = c.limit_d7;
      document.getElementById('ld30').value = c.limit_d30;
    }

    // Populate GitHub PAT and device labels (only if user is not editing)
    if(!_limDirty){
      const patEl = document.getElementById('github-pat');
      const tog = document.getElementById('multi-toggle');
      if(tog){ tog.checked = !!c.multi_user; cfg.multi_user = !!c.multi_user; _showMultiSection(!!c.multi_user, !!c.github_pat); }
      if(patEl && !patEl.dataset.dirty) patEl.value = c.github_pat || '';
      _renderDeviceLabels(c.devices || {}, c.gists || {}, s.device_names || {});
    }
  }catch(e){ console.error('refresh failed:', e); }
}

function _renderDeviceLabels(devices, gists, device_names){
  const container = document.getElementById('device-labels-inputs');
  if(!container) return;
  // Build set of all known hostnames: local + gist keys + device_names keys
  const allHosts = new Set([...Object.keys(gists), ...Object.keys(device_names)]);
  if(allHosts.size === 0){ container.innerHTML = '<div style="font-size:.7rem;color:#484f58">No remote devices connected yet.</div>'; return; }
  container.innerHTML = [...allHosts].map(h => {
    const label = devices[h] || device_names[h] || h;
    return `<div class="lim-field">
      <label>${esc(label)}</label>
      <input class="lim-in device-label-in" data-host="${esc(h)}" value="${esc(label)}" placeholder="${esc(h)}" oninput="_limDirty=true">
    </div>`;
  }).join('');
}

function setWarn(v,val=true){ v=parseInt(v); document.getElementById('ws').value=v; document.getElementById('wi').value=v; document.getElementById('warn-disp').textContent=v+'%'; cfg.warn_at=v; if(val)doValidate(); }
function setStop(v,val=true){ v=parseInt(v); document.getElementById('ss').value=v; document.getElementById('si').value=v; document.getElementById('stop-disp').textContent=v+'%'; cfg.stop_at=v; if(val)doValidate(); }
function onWarn(v){ _limDirty=true; setWarn(v); }
function onStop(v){ _limDirty=true; setStop(v); }
function onLim(k,v){ _limDirty=true; cfg['limit_'+k]=parseInt(v); }

function doValidate(){
  const wm=document.getElementById('wmsg'), sm=document.getElementById('smsg');
  wm.className='vmsg'; sm.className='vmsg';
  if(cfg.warn_at>=cfg.stop_at){ wm.textContent='Must be less than stop'; wm.className='vmsg err'; sm.textContent='Must be greater than warning'; sm.className='vmsg err'; return false; }
  return true;
}

async function doSave(){
  if(!doValidate()) return;
  const btn=document.getElementById('save-btn'), msg=document.getElementById('save-msg');
  btn.disabled=true; btn.textContent='Saving…';

  // Collect device labels
  const deviceLabels = {};
  document.querySelectorAll('.device-label-in').forEach(el => {
    const host = el.dataset.host;
    const val  = el.value.trim();
    if(host && val) deviceLabels[host] = val;
  });

  const pat = (document.getElementById('github-pat')?.value || '').trim();

  try{
    const r=await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({
        warn_at:cfg.warn_at, stop_at:cfg.stop_at,
        limit_h5:cfg.limit_h5, limit_h24:cfg.limit_h24,
        limit_d7:cfg.limit_d7, limit_d30:cfg.limit_d30,
        github_pat: pat,
        devices: deviceLabels,
        multi_user: cfg.multi_user,
      })});
    if(r.ok){
      btn.className='btn-save ok'; btn.textContent='✓ Saved';
      msg.textContent='Saved — menu bar updates on next Claude response';
      _limDirty=false;
      setTimeout(()=>{btn.className='btn-save';btn.textContent='Save Settings';btn.disabled=false;msg.textContent='';},2500);
      refresh();
    } else {
      msg.textContent = r.status===409 ? (await r.json()).error : 'Error saving';
      btn.disabled=false; btn.textContent='Save Settings';
    }
  }catch(e){ msg.textContent='Error saving'; btn.disabled=false; btn.textContent='Save Settings'; }
}

async function doQuit(){
  if(!confirm('Quit the menu bar app?')) return;
  await fetch('/api/quit', {method:'POST'});
  document.body.innerHTML = '<div style="text-align:center;padding:60px;color:#8b949e;font-family:system-ui">Menu bar app stopped.<br><br><small>Relaunch from terminal or login again.</small></div>';
}

// ── graph constants ───────────────────────────────────────────────────────────
const TOTAL_COLOR='#e6edf3';
const GW=240,GH=150,GPL=4,GPR=4,GPT=10,GPB=4;
const GplotW=GW-GPL-GPR, GplotH=GH-GPT-GPB;

const DEVICE_COLORS = ['#58a6ff','#bc8cff','#f0883e','#3fb950','#d29922','#f85149'];

function _cubicPath(pts){
  let d=`M${pts[0].x.toFixed(1)},${pts[0].y.toFixed(1)}`;
  for(let i=1;i<pts.length;i++){
    const dx=(pts[i].x-pts[i-1].x)/2.6;
    d+=` C${(pts[i-1].x+dx).toFixed(1)},${pts[i-1].y.toFixed(1)} ${(pts[i].x-dx).toFixed(1)},${pts[i].y.toFixed(1)} ${pts[i].x.toFixed(1)},${pts[i].y.toFixed(1)}`;
  }
  return d;
}

const _cls=(p,w,s)=>p>=s?'danger':p>=w?'warn':'safe';
const _fmtM=n=>n>=1e6?(n/1e6).toFixed(2)+'M':n>=1000?(n/1000).toFixed(0)+'K':String(Math.round(n));

function _buildSlots(daily, seven_day_resets_at){
  // Always render exactly 7 calendar-day slots starting at the billing-window start;
  // only days inside the current window (and not in the future) get data.
  const ymd = d => d.toISOString().slice(0,10);
  const now = new Date();
  const localToday = now.getFullYear()+'-'+String(now.getMonth()+1).padStart(2,'0')+'-'+String(now.getDate()).padStart(2,'0');
  const keys = Object.keys(daily).sort();
  const lastKey = keys.length && keys[keys.length-1] > localToday ? keys[keys.length-1] : localToday;
  // Anchor the axis to the billing window start (resets_at - 7d, local date) so days
  // from the previous window never appear. Without resets_at, fall back to the last 7 days.
  let startMs;
  let winStart = null;
  if(seven_day_resets_at){
    const s = new Date(seven_day_resets_at*1000 - 7*24*3600*1000);
    winStart = s.getFullYear()+'-'+String(s.getMonth()+1).padStart(2,'0')+'-'+String(s.getDate()).padStart(2,'0');
    startMs = Date.parse(winStart+'T00:00:00Z');
    // If the newest data day falls past the 7 slots (window spans 8 dates), slide forward.
    const lastMs = Date.parse(lastKey+'T00:00:00Z');
    if(lastMs > startMs + 6*24*3600*1000) startMs = lastMs - 6*24*3600*1000;
  } else {
    startMs = Date.parse(lastKey+'T00:00:00Z') - 6*24*3600*1000;
  }
  const allDays = [];
  for(let i=0; i<7; i++) allDays.push(ymd(new Date(startMs + i*24*3600*1000)));
  // Invariant: pastKeys is a subset of allDays, so _xOf never returns an off-axis x.
  const pastKeys = keys.filter(k => allDays.includes(k) && k <= localToday && (!winStart || k >= winStart));
  return { allDays, pastKeys };
}

function _xOf(key, allDays){
  const i = Math.max(0, allDays.indexOf(key));  // never draw outside the plot area
  return GPL + (allDays.length > 1 ? i*(GplotW/(allDays.length-1)) : GplotW/2);
}

function _xlabels(allDays, pastKeys, hoverKey){
  return allDays.map(k=>{
    const isPast = pastKeys.includes(k);
    const isToday = isPast && k === pastKeys[pastKeys.length-1];
    const isHover = k === hoverKey;
    const d = new Date(k+'T00:00:00Z');
    const label = isToday ? 'Today' : d.toLocaleDateString('en-US',{weekday:'short'});
    const sub   = d.toLocaleDateString('en-US',{month:'short',day:'numeric'});
    const c     = isToday ? 'g-today' : (isHover ? 'g-hl' : '');
    const style = isPast ? '' : 'opacity:.28';
    return `<span class="${c}" style="${style}">${label}<br><span style="font-size:.46rem">${sub.split(' ')[1]}</span></span>`;
  }).join('');
}

function _getDeviceOrder(device_buckets){
  const all = new Set();
  Object.values(device_buckets).forEach(d => Object.keys(d).forEach(k => all.add(k)));
  return [...all].sort();
}

// ── module-level graph state ──────────────────────────────────────────────────
let _g_state = null;   // { device_buckets, allDays, pastKeys, limit_d7, warn_at, stop_at }
let _g1hoverDay = null;
let _g2hoverDay = null;

// ── stacked bar: Daily Usage ──────────────────────────────────────────────────
function _drawStackedBars(){
  const svg = document.getElementById('g-svg1');
  if(!svg || !_g_state) return;
  const { device_buckets, allDays, pastKeys, limit_d7, warn_at, stop_at } = _g_state;
  if(!pastKeys.length) return;

  const devices   = _getDeviceOrder(device_buckets);
  const dailyAlloc = limit_d7 / 7;
  const maxY      = dailyAlloc * 1.35;
  const refY      = GPT + GplotH * (1 - dailyAlloc / maxY);
  const BAR_W     = Math.min(22, GplotW / allDays.length * 0.65);

  let html = `<line x1="${GPL}" y1="${refY.toFixed(1)}" x2="${GPL+GplotW}" y2="${refY.toFixed(1)}" stroke="#fff" stroke-opacity="0.07" stroke-width="1" stroke-dasharray="3 3"/>`;

  if(_g1hoverDay){
    const hx = _xOf(_g1hoverDay, allDays);
    html += `<line x1="${hx.toFixed(1)}" y1="${GPT}" x2="${hx.toFixed(1)}" y2="${GPT+GplotH}" stroke="#fff" stroke-opacity="0.1" stroke-width="1"/>`;
  }

  pastKeys.forEach(day => {
    const dayData = device_buckets[day] || {};
    const cx      = _xOf(day, allDays);
    const isHover = day === _g1hoverDay;
    let cumTok    = 0;

    devices.forEach((dev, di) => {
      const tok = dayData[dev] || 0;
      if(tok === 0) return;
      const y1    = GPT + GplotH * (1 - Math.min((cumTok + tok) / maxY, 1));
      const y2    = GPT + GplotH * (1 - Math.min(cumTok / maxY, 1));
      const h     = Math.max(1, y2 - y1);
      const color = DEVICE_COLORS[di % DEVICE_COLORS.length];
      html += `<rect x="${(cx - BAR_W/2).toFixed(1)}" y="${y1.toFixed(1)}" width="${BAR_W.toFixed(1)}" height="${h.toFixed(1)}" fill="${color}" opacity="${isHover?1:0.82}" rx="2"/>`;
      cumTok += tok;
    });
  });

  svg.innerHTML = html;

  const xl = document.getElementById('g-xl1');
  xl.style.gridTemplateColumns = `repeat(${allDays.length},1fr)`;
  xl.innerHTML = _xlabels(allDays, pastKeys, _g1hoverDay);
  _renderLegend('g-legend1', devices);
}

// ── multi-line: 7-Day Burn ────────────────────────────────────────────────────
function _drawMultiBurn(){
  const svg = document.getElementById('g-svg2');
  if(!svg || !_g_state) return;
  const { device_buckets, allDays, pastKeys, limit_d7, warn_at, stop_at } = _g_state;
  if(!pastKeys.length) return;

  const { seven_day_pct, windows_d7 } = _g_state;
  const devices = _getDeviceOrder(device_buckets);
  const maxY    = limit_d7 * 1.08;

  // Compute scaling factor so the last point aligns with the official 7-day percentage.
  // daily_buckets cumulative can differ from windows.d7 (rolling vs calendar days).
  const rawTotal = pastKeys.reduce((s, day) =>
    s + Object.values(device_buckets[day] || {}).reduce((a, v) => a + v, 0), 0);
  const officialTotal = seven_day_pct != null ? seven_day_pct / 100 * limit_d7
    : (windows_d7 || rawTotal);
  const scale = rawTotal > 0 ? officialTotal / rawTotal : 1;

  const yAxis = [0,25,50,75,100].map(pct => {
    const y = GPT + GplotH*(1 - pct/100*(limit_d7/maxY));
    return `<text x="${GPL-2}" y="${(y+3).toFixed(1)}" fill="#484f58" font-size="8" font-family="-apple-system,sans-serif" text-anchor="end">${pct}%</text>
    <line x1="${GPL}" y1="${y.toFixed(1)}" x2="${GPL+GplotW}" y2="${y.toFixed(1)}" stroke="#fff" stroke-opacity="${pct===100?0.14:0.05}" stroke-width="1" stroke-dasharray="${pct===100?'4 4':'2 4'}"/>`;
  }).join('');

  let lines = '';

  if(_g2hoverDay){
    const hx = _xOf(_g2hoverDay, allDays);
    lines += `<line x1="${hx.toFixed(1)}" y1="${GPT}" x2="${hx.toFixed(1)}" y2="${GPT+GplotH}" stroke="#fff" stroke-opacity="0.1" stroke-width="1"/>`;
  }

  // Total line: the official 7-day % covers all devices on the account, so the
  // headline number only lines up with the sum of the per-device lines.
  if(devices.length > 1){
    let cumAll = 0;
    const tpts = pastKeys.map(day => {
      cumAll += Object.values(device_buckets[day] || {}).reduce((a, v) => a + v, 0);
      const sc = cumAll * scale;
      return { x: _xOf(day, allDays), y: GPT + GplotH*(1 - Math.min(sc/maxY,1)), day };
    });
    if(tpts.length >= 2){
      lines += `<path d="${_cubicPath(tpts)}" fill="none" stroke="${TOTAL_COLOR}" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" style="filter:drop-shadow(0 0 4px rgba(230,237,243,.55))"/>`;
    }
    tpts.forEach(p => {
      const isToday = p.day === pastKeys[pastKeys.length-1];
      lines += `<circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${isToday?4.5:3}" fill="${TOTAL_COLOR}" stroke="#161b22" stroke-width="1.5"/>`;
    });
  }

  devices.forEach((dev, di) => {
    const color = DEVICE_COLORS[di % DEVICE_COLORS.length];
    let cum     = 0;
    const pts   = pastKeys.map(day => {
      cum += (device_buckets[day] || {})[dev] || 0;
      const scaledCum = cum * scale;
      return { x: _xOf(day, allDays), y: GPT + GplotH*(1 - Math.min(scaledCum/maxY,1)), cum: scaledCum, day };
    });

    if(pts.length >= 2){
      lines += `<path d="${_cubicPath(pts)}" fill="none" stroke="${color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>`;
    }

    // Future dashed extension
    if(allDays.length > pastKeys.length && pts.length > 0){
      const last    = pts[pts.length-1];
      const futureX = _xOf(allDays[allDays.length-1], allDays);
      lines += `<line x1="${last.x.toFixed(1)}" y1="${last.y.toFixed(1)}" x2="${futureX.toFixed(1)}" y2="${last.y.toFixed(1)}" stroke="${color}" stroke-width="1" stroke-dasharray="3 4" opacity="0.4"/>`;
    }

    // Dots
    pts.forEach(p => {
      const isHover = p.day === _g2hoverDay;
      const isToday = p.day === pastKeys[pastKeys.length-1];
      const r       = isHover ? 5 : (isToday ? 3.5 : 2.5);
      lines += `<circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${r}" fill="${color}" stroke="#161b22" stroke-width="1.5"/>`;
    });
  });

  svg.innerHTML = yAxis + lines;

  const xl = document.getElementById('g-xl2');
  xl.style.gridTemplateColumns = `repeat(${allDays.length},1fr)`;
  xl.innerHTML = _xlabels(allDays, pastKeys, _g2hoverDay);
  _renderLegend('g-legend2', devices, true);
}

// ── legend ────────────────────────────────────────────────────────────────────
function _renderLegend(id, devices, withTotal){
  const el = document.getElementById(id);
  if(!el) return;
  if(devices.length <= 1){ el.innerHTML = ''; return; }
  el.innerHTML = devices.map((dev, i) =>
    `<span style="display:inline-flex;align-items:center;gap:4px;font-size:.58rem;color:#8b949e">` +
    `<span style="width:7px;height:7px;border-radius:50%;background:${DEVICE_COLORS[i%DEVICE_COLORS.length]};flex-shrink:0"></span>${esc(dev)}</span>`
  ).join('') + (withTotal
    ? `<span style="display:inline-flex;align-items:center;gap:4px;font-size:.58rem;color:#8b949e">` +
      `<span style="width:7px;height:7px;border-radius:50%;background:${TOTAL_COLOR};flex-shrink:0"></span>Total</span>`
    : '');
}

// ── hover ─────────────────────────────────────────────────────────────────────
function _attachMultiHover(){
  // Daily Usage bars
  const s1 = document.getElementById('g-svg1');
  if(s1){
    s1.addEventListener('mousemove', e => {
      if(!_g_state || !_g_state.pastKeys.length) return;
      const { device_buckets, allDays, pastKeys, limit_d7, warn_at, stop_at } = _g_state;
      const rect = s1.getBoundingClientRect();
      const mx   = (e.clientX - rect.left) / rect.width * GW;
      let bestDay = null, bestDx = Infinity;
      pastKeys.forEach(day => { const dx = Math.abs(_xOf(day, allDays) - mx); if(dx < bestDx){ bestDx=dx; bestDay=day; } });
      if(bestDay === _g1hoverDay) return;
      _g1hoverDay = bestDay;

      const devices  = _getDeviceOrder(device_buckets);
      const dayData  = device_buckets[bestDay] || {};
      const total    = devices.reduce((s,d) => s+(dayData[d]||0), 0);
      const dailyAlloc = limit_d7 / 7;
      const d        = new Date(bestDay+'T00:00:00Z');
      const isToday  = bestDay === pastKeys[pastKeys.length-1];
      document.getElementById('g1-day').textContent = isToday ? 'Today' : d.toLocaleDateString('en-US',{weekday:'short'})+', '+d.toLocaleDateString('en-US',{month:'short',day:'numeric'});

      const valEl = document.getElementById('g1-val');
      if(devices.length > 1){
        valEl.innerHTML = devices.map((dev,di) => {
          const tok = dayData[dev]||0;
          if(!tok) return '';
          return `<span style="color:${DEVICE_COLORS[di%DEVICE_COLORS.length]}">${esc(dev)}: ${_fmtM(tok)}</span>`;
        }).filter(Boolean).join(' · ') + (total ? ` <span style="color:#8b949e">(${_fmtM(total)} total)</span>` : '');
      } else {
        const pct = dailyAlloc ? total/dailyAlloc*100 : 0;
        valEl.textContent = _fmtM(total)+' ('+pct.toFixed(1)+'% of daily)';
      }
      document.getElementById('g1-callout').style.opacity = '1';
      _drawStackedBars();
    });
    s1.addEventListener('mouseleave', () => {
      _g1hoverDay = null;
      document.getElementById('g1-callout').style.opacity = '0';
      _drawStackedBars();
    });
  }

  // 7-Day Burn lines
  const s2 = document.getElementById('g-svg2');
  if(s2){
    s2.addEventListener('mousemove', e => {
      if(!_g_state || !_g_state.pastKeys.length) return;
      const { device_buckets, allDays, pastKeys, limit_d7, warn_at, stop_at } = _g_state;
      const rect = s2.getBoundingClientRect();
      const mx   = (e.clientX - rect.left) / rect.width * GW;
      let bestDay = null, bestDx = Infinity;
      pastKeys.forEach(day => { const dx = Math.abs(_xOf(day, allDays) - mx); if(dx < bestDx){ bestDx=dx; bestDay=day; } });
      if(bestDay === _g2hoverDay) return;
      _g2hoverDay = bestDay;

      const devices = _getDeviceOrder(device_buckets);
      const d       = new Date(bestDay+'T00:00:00Z');
      const isToday = bestDay === pastKeys[pastKeys.length-1];
      document.getElementById('g2-day').textContent = isToday ? 'Today' : d.toLocaleDateString('en-US',{weekday:'short'})+', '+d.toLocaleDateString('en-US',{month:'short',day:'numeric'});

      const valEl = document.getElementById('g2-val');
      const { seven_day_pct: sdp, windows_d7: wd7 } = _g_state;
      const rawTot = pastKeys.reduce((s, dk) => s + Object.values(device_buckets[dk]||{}).reduce((a,v)=>a+v,0), 0);
      const offTot = sdp != null ? sdp/100*limit_d7 : (wd7 || rawTot);
      const hoverScale = rawTot > 0 ? offTot / rawTot : 1;
      if(devices.length > 1){
        // Cumulative per device up to this day
        valEl.innerHTML = devices.map((dev, di) => {
          let cum = 0;
          for(const dk of pastKeys){ cum += (device_buckets[dk]||{})[dev]||0; if(dk===bestDay) break; }
          const pct = limit_d7 ? cum*hoverScale/limit_d7*100 : 0;
          return `<span style="color:${DEVICE_COLORS[di%DEVICE_COLORS.length]}">${esc(dev)}: ${_fmtM(cum*hoverScale)} (${pct.toFixed(1)}%)</span>`;
        }).join(' · ');
        let cumAll = 0;
        for(const dk of pastKeys){ cumAll += Object.values(device_buckets[dk]||{}).reduce((a,v)=>a+v,0); if(dk===bestDay) break; }
        valEl.innerHTML += ` · <span style="color:${TOTAL_COLOR}">Total: ${_fmtM(cumAll*hoverScale)} (${(limit_d7 ? cumAll*hoverScale/limit_d7*100 : 0).toFixed(1)}%)</span>`;
      } else {
        let cum = 0;
        for(const dk of pastKeys){ cum += Object.values(device_buckets[dk]||{}).reduce((s,v)=>s+v,0); if(dk===bestDay) break; }
        const pct = limit_d7 ? cum*hoverScale/limit_d7*100 : 0;
        valEl.textContent = _fmtM(cum*hoverScale)+' total ('+pct.toFixed(1)+'%)';
      }
      document.getElementById('g2-callout').style.opacity = '1';
      _drawMultiBurn();
    });
    s2.addEventListener('mouseleave', () => {
      _g2hoverDay = null;
      document.getElementById('g2-callout').style.opacity = '0';
      _drawMultiBurn();
    });
  }
}

// ── renderGraphs ──────────────────────────────────────────────────────────────
function renderGraphs(device_buckets, daily, limit_d7, warn_at, stop_at, seven_day_resets_at, seven_day_pct, windows_d7){
  if(!daily || Object.keys(daily).length === 0) return;

  const { allDays, pastKeys } = _buildSlots(daily, seven_day_resets_at);
  if(!pastKeys.length) return;

  // Build device_buckets from plain daily if no multi-device data yet
  let db = device_buckets && Object.keys(device_buckets).length > 0 ? device_buckets : null;
  if(!db){
    db = {};
    Object.entries(daily).forEach(([day, tok]) => { if(tok > 0) db[day] = {'This Device': tok}; });
  }

  _g_state = { device_buckets: db, allDays, pastKeys, limit_d7, warn_at, stop_at, seven_day_pct, windows_d7 };

  // Peak
  let peakTok = 0;
  pastKeys.forEach(day => {
    const tot = Object.values(db[day]||{}).reduce((s,v)=>s+v, 0);
    if(tot > peakTok) peakTok = tot;
  });
  const dailyAlloc = limit_d7 / 7;
  const peakPct    = dailyAlloc ? peakTok/dailyAlloc*100 : 0;
  const peakEl     = document.getElementById('g1-peak');
  if(peakEl){ peakEl.textContent = _fmtM(peakTok); peakEl.className = 'gc-val ' + _cls(peakPct, warn_at, stop_at); }

  const burnPct = seven_day_pct != null ? seven_day_pct
    : (windows_d7 && limit_d7 ? windows_d7/limit_d7*100 : 0);
  const burnEl = document.getElementById('g2-pct');
  if(burnEl){ burnEl.textContent = burnPct.toFixed(1)+'%'; burnEl.className = 'gc-val '+_cls(burnPct, warn_at, stop_at); }

  _drawStackedBars();
  _drawMultiBurn();
}

_attachMultiHover();
refresh();
setInterval(refresh, 15000);
</script>
</body>
</html>"""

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
                    "limit_h5":   int(data.get("limit_h5",   900_000)),
                    "limit_h24":  int(data.get("limit_h24",  2_000_000)),
                    "limit_d7":   int(data.get("limit_d7",   10_000_000)),
                    "limit_d30":  int(data.get("limit_d30",  35_000_000)),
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
            start = datetime.fromtimestamp(resets_at - 7 * 86400).strftime("%Y-%m-%d")
            days = [d for d in db if d >= start]
        else:
            days = sorted(db)[-7:]
        combined = sum(sum(db[d].values()) for d in days)
        if not combined:
            return config
        limit_d7 = round(combined / (pct / 100))
        old = config.get("limit_d7") or 0
        if old and abs(limit_d7 - old) / old < 0.01:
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
            total        = config.get("limit_h5", 2_340_000)
            used         = 0
            has_official = False
        elif official_pct is not None:
            pct          = min(100.0, float(official_pct))
            total        = 100
            used         = pct
            has_official = True
        else:
            total        = config.get("limit_h5", 2_340_000)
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
        actual_limit = config.get("limit_h5", 3_454_000)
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

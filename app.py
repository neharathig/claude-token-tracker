#!/usr/bin/env python3
"""Claude Token Tracker — macOS menu bar app with settings web UI."""
import rumps
import json
import os
import tempfile
import threading
import subprocess
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime, timezone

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
STATE_FILE  = os.path.join(BASE_DIR, "state.json")
PORT        = 8765

DEFAULT_CONFIG = {
    "warn_at":   50,
    "stop_at":   60,
    "limit_h5":  3_454_000,
    "limit_h24": 494_000,
    "limit_d7":  3_454_000,
    "limit_d30": 14_803_000,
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

def save_config(cfg):
    fd, tmp = tempfile.mkstemp(dir=BASE_DIR, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp, CONFIG_FILE)
        _file_cache["config_mtime"] = None  # force reload on next tick
    except Exception:
        try: os.unlink(tmp)
        except: pass

RATE_FILE = os.path.join(BASE_DIR, "rate_state.json")

def load_state():
    try:
        s_mtime = os.path.getmtime(STATE_FILE)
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
        with open(STATE_FILE) as f:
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

    # White below warning threshold, warm yellow at warning threshold, red at stop threshold
    if pct < warn_at:
        fg    = NSColor.colorWithWhite_alpha_(1.0, 0.85)
        track = NSColor.colorWithWhite_alpha_(1.0, 0.15)
    elif pct >= stop_at:
        fg    = NSColor.colorWithRed_green_blue_alpha_(248/255., 81/255.,  73/255., 0.9)
        track = NSColor.colorWithRed_green_blue_alpha_(248/255., 81/255.,  73/255., 0.15)
    else:
        fg    = NSColor.colorWithRed_green_blue_alpha_(251/255., 191/255., 36/255., 0.9)
        track = NSColor.colorWithRed_green_blue_alpha_(251/255., 191/255., 36/255., 0.15)

    # Track: full circle
    t = NSBezierPath.bezierPath()
    t.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_(
        (cx, cy), r, 0, 360)
    t.setLineWidth_(lw)
    track.setStroke()
    t.stroke()

    # Progress arc: clockwise from 12 o'clock (90° in AppKit's y-up coords)
    if pct > 0:
        sweep = 360.0 * pct / 100.0
        p = NSBezierPath.bezierPath()
        p.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise_(
            (cx, cy), r, 90.0, 90.0 - sweep, True)
        p.setLineWidth_(lw)
        p.setLineCapStyle_(1)   # NSRoundLineCapStyle
        fg.setStroke()
        p.stroke()

    img.unlockFocus()

    tiff   = img.TIFFRepresentation()
    bitmap = NSBitmapImageRep.imageRepWithData_(tiff)
    png    = bitmap.representationUsingType_properties_(4, None)  # NSPNGFileType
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

    # White → warm yellow → red matching warning/stop thresholds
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
.gc-callout{font-size:.62rem;min-height:20px;margin-bottom:7px;transition:opacity .15s;line-height:1.4}
.g-svg{width:100%;display:block;overflow:visible;cursor:crosshair}
.g-xlabels{display:grid;grid-template-columns:repeat(7,1fr);margin-top:5px}
.g-xlabels span{font-size:.5rem;color:#484f58;text-align:center;line-height:1.3}
.g-xlabels span.g-hl{color:#e6edf3;font-weight:700}
.g-xlabels span.g-today{color:#58a6ff;font-weight:700}
</style>
</head>
<body>
<div class="wrap">
  <h1>🤖 Claude Token Tracker</h1>
  <p class="sub"><span class="refresh-dot"></span>Auto-refreshes every 15s</p>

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

    <button class="btn-save" id="save-btn" onclick="doSave()" style="margin-top:20px">Save Settings</button>
    <div class="save-msg" id="save-msg"></div>

    <hr>
    <div style="text-align:right">
      <button onclick="doQuit()" style="padding:7px 14px;background:transparent;color:#484f58;border:1px solid #21262d;border-radius:6px;font-size:.8rem;cursor:pointer">⏻ Quit App</button>
    </div>
  </div>
</div>

<script>
let cfg = {warn_at:50, stop_at:60, limit_h5:900000, limit_h24:2000000, limit_d7:10000000, limit_d30:35000000};
let _limDirty = false;  // true while user is editing a limit field — suppresses auto-refresh overwrite

function updateFavicon(pct, cl){
  const color = {safe:'#3fb950', warn:'#d29922', danger:'#f85149'}[cl] || '#3fb950';
  const circ  = 69.1;
  const arc   = Math.max(0, (pct / 100 * circ)).toFixed(1);
  const svg   = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><circle cx="16" cy="16" r="11" fill="none" stroke="#ffffff26" stroke-width="4"/><circle cx="16" cy="16" r="11" fill="none" stroke="${color}" stroke-width="4" stroke-linecap="round" stroke-dasharray="${arc} ${circ}" stroke-dashoffset="0" transform="rotate(-90 16 16)"/></svg>`;
  document.getElementById('favicon').href = 'data:image/svg+xml,' + encodeURIComponent(svg);
}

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
    const c = await cRes.json();
    cfg = c;

    const w   = s.windows || {};
    const h5  = w.h5  || 0;
    const lh5 = c.limit_h5  || 900000;
    if(s.stale){ document.getElementById('p-reset').textContent = 'No rate data from Claude Code'; }
    // Prefer official % from claude -p /usage when available
    const pct = (s.official_pct != null && s.official_pct > 0) ? Math.min(100, s.official_pct) : (lh5 ? Math.min(100, h5/lh5*100) : 0);
    const cl  = cls(pct, c.warn_at, c.stop_at);

    updateFavicon(pct, cl);
    document.getElementById('big-pct').textContent  = pct.toFixed(1)+'%';
    document.getElementById('big-pct').className    = 'big-pct '+cl;
    document.getElementById('p-detail').textContent = s.official_pct != null ? fmt(h5)+' tokens (Anthropic reported)' : fmt(h5)+' / '+fmt(lh5)+' tokens';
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

    // For h5, derive used tokens from official_pct × limit so the count is always
    // consistent with the percentage (JSONL h5 is a rolling window, not Anthropic's
    // fixed billing window, so using it directly produces inconsistent numbers).
    const h5Display = s.official_pct != null ? Math.round(s.official_pct / 100 * c.limit_h5) : h5;
    setWin('h5',  h5Display, c.limit_h5,  c.warn_at, c.stop_at, s.official_pct  ?? null, false);
    setWin('h24', w.h24||0, c.limit_h24, c.warn_at, c.stop_at, s.h24_est_pct   ?? null, true);
    setWin('d7',  w.d7||0,  c.limit_d7,  c.warn_at, c.stop_at, s.seven_day_pct ?? null, false);
    setWin('d30', w.d30||0, c.limit_d30, c.warn_at, c.stop_at, s.d30_est_pct   ?? null, true);

    if(s.last_updated){
      const d = new Date(s.last_updated);
      const t = d.toLocaleTimeString('en-US',{hour:'2-digit',minute:'2-digit'});
      document.getElementById('upd-time').textContent = 'Tokens last scanned at '+t;
    }

    // 5h reset countdown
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

    // 7d: calculate real day number from the actual 7-day billing window reset time
    if(s.seven_day_resets_at){
      const windowEnd   = s.seven_day_resets_at * 1000;          // ms
      const windowStart = windowEnd - 7*24*3600*1000;
      const dayNum      = Math.min(7, Math.max(1, Math.floor((Date.now() - windowStart) / (24*3600*1000)) + 1));
      const resetDate   = new Date(windowEnd);
      const resetLabel  = resetDate.toLocaleDateString('en-US',{month:'short',day:'numeric'});
      document.getElementById('d7-range').textContent = 'Day '+dayNum+'/7 · resets '+resetLabel;
    } else {
      document.getElementById('d7-range').textContent = 'waiting for data…';
    }

    renderGraphs(s.daily_buckets||{}, c.limit_d7||10000000, c.warn_at, c.stop_at, s.seven_day_resets_at||null, s.seven_day_pct??null, (s.windows&&s.windows.d7)||null);
    setWarn(c.warn_at, false); setStop(c.stop_at, false);
    if(!_limDirty){
      document.getElementById('lh5').value  = c.limit_h5;
      document.getElementById('lh24').value = c.limit_h24;
      document.getElementById('ld7').value  = c.limit_d7;
      document.getElementById('ld30').value = c.limit_d30;
    }
  }catch(e){ console.error('refresh failed:', e); }
}

function setWarn(v,val=true){ v=parseInt(v); document.getElementById('ws').value=v; document.getElementById('wi').value=v; document.getElementById('warn-disp').textContent=v+'%'; cfg.warn_at=v; if(val)doValidate(); }
function setStop(v,val=true){ v=parseInt(v); document.getElementById('ss').value=v; document.getElementById('si').value=v; document.getElementById('stop-disp').textContent=v+'%'; cfg.stop_at=v; if(val)doValidate(); }
function onWarn(v){ setWarn(v); }
function onStop(v){ setStop(v); }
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
  try{
    const r=await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({warn_at:cfg.warn_at,stop_at:cfg.stop_at,
        limit_h5:cfg.limit_h5,limit_h24:cfg.limit_h24,limit_d7:cfg.limit_d7,limit_d30:cfg.limit_d30})});
    if(r.ok){
      btn.className='btn-save ok'; btn.textContent='✓ Saved';
      msg.textContent='Saved — menu bar updates on next Claude response';
      _limDirty=false;
      setTimeout(()=>{btn.className='btn-save';btn.textContent='Save Settings';btn.disabled=false;msg.textContent='';},2500);
      refresh();
    }
  }catch(e){ msg.textContent='Error saving'; btn.disabled=false; btn.textContent='Save Settings'; }
}

async function doQuit(){
  if(!confirm('Quit the menu bar app?')) return;
  await fetch('/api/quit', {method:'POST'});
  document.body.innerHTML = '<div style="text-align:center;padding:60px;color:#8b949e;font-family:system-ui">Menu bar app stopped.<br><br><small>Relaunch from terminal or login again.</small></div>';
}

// ── dual graph helpers ────────────────────────────────────────────────────────
const GW=240,GH=150,GPL=4,GPR=4,GPT=10,GPB=4;
const GplotW=GW-GPL-GPR, GplotH=GH-GPT-GPB;

function _cubicPath(pts){
  let d=`M${pts[0].x.toFixed(1)},${pts[0].y.toFixed(1)}`;
  for(let i=1;i<pts.length;i++){
    const dx=(pts[i].x-pts[i-1].x)/2.6;
    d+=` C${(pts[i-1].x+dx).toFixed(1)},${pts[i-1].y.toFixed(1)} ${(pts[i].x-dx).toFixed(1)},${pts[i].y.toFixed(1)} ${pts[i].x.toFixed(1)},${pts[i].y.toFixed(1)}`;
  }
  return d;
}

const _COLOR={safe:'#3fb950',warn:'#d29922',danger:'#f85149'};
const _cls=(p,w,s)=>p>=s?'danger':p>=w?'warn':'safe';
const _fmtM=n=>n>=1e6?(n/1e6).toFixed(2)+'M':n>=1000?(n/1000).toFixed(0)+'K':String(n);

let _g1hi=null, _g2hi=null;

function _buildSlots(daily, seven_day_resets_at){
  const allPast = Object.keys(daily).sort();
  if(!seven_day_resets_at) return { allDays: allPast, pastKeys: allPast };
  const windowStart = new Date((seven_day_resets_at - 7*24*3600) * 1000);
  const startDate = windowStart.toISOString().slice(0,10);
  const allDays = [];
  for(let i=0; i<7; i++){
    const d = new Date(windowStart.getTime() + i*24*3600*1000);
    allDays.push(d.toISOString().slice(0,10));
  }
  const pastKeys = allPast.filter(k => k >= startDate);
  return { allDays, pastKeys };
}

function _xOf(key, allDays){
  const i = allDays.indexOf(key);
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
    const cls   = isToday ? 'g-today' : (isHover ? 'g-hl' : '');
    const style = isPast ? '' : 'opacity:.28';
    return `<span class="${cls}" style="${style}">${label}<br><span style="font-size:.46rem">${sub.split(' ')[1]}</span></span>`;
  }).join('');
}

function _buildDayPts(daily, limit_d7, warn_at, stop_at, seven_day_resets_at){
  const {allDays, pastKeys} = _buildSlots(daily, seven_day_resets_at);
  if(!pastKeys.length) return [];
  const dailyAlloc = limit_d7 / 7;
  const maxY = dailyAlloc * 1.35;
  return pastKeys.map(k=>{
    const tok = daily[k]||0;
    const pct = dailyAlloc ? tok/dailyAlloc*100 : 0;
    const isToday = k === pastKeys[pastKeys.length-1];
    const d = new Date(k+'T00:00:00Z');
    return {
      x: _xOf(k, allDays),
      y: GPT + GplotH*(1-Math.min(tok,maxY)/maxY),
      tok, pct, isToday, allDays, pastKeys,
      label: isToday ? 'Today' : d.toLocaleDateString('en-US',{weekday:'short'}),
      sub: d.toLocaleDateString('en-US',{month:'short',day:'numeric'}),
      maxY, dailyAlloc
    };
  });
}

function _buildCumPts(daily, limit_d7, warn_at, stop_at, seven_day_resets_at, windows_d7){
  const {allDays, pastKeys} = _buildSlots(daily, seven_day_resets_at);
  if(!pastKeys.length) return [];
  const maxY = limit_d7 * 1.08;
  // Scale daily bucket totals to match the authoritative windows.d7 rolling total
  const rawTotal = pastKeys.reduce((s,k)=>s+(daily[k]||0), 0);
  const scale = (windows_d7 && rawTotal > 0) ? windows_d7 / rawTotal : 1;
  let cum=0;
  return pastKeys.map(k=>{
    cum += (daily[k]||0) * scale;
    const pct = limit_d7 ? cum/limit_d7*100 : 0;
    const isToday = k === pastKeys[pastKeys.length-1];
    const d = new Date(k+'T00:00:00Z');
    return {
      x: _xOf(k, allDays),
      y: GPT + GplotH*(1-cum/maxY),
      cum, pct, isToday, allDays, pastKeys,
      label: isToday ? 'Today' : d.toLocaleDateString('en-US',{weekday:'short'}),
      sub: d.toLocaleDateString('en-US',{month:'short',day:'numeric'}),
      maxY
    };
  });
}

function _drawDaily(pts, hoverIdx, warn_at, stop_at){
  const svg = document.getElementById('g-svg1');
  if(!svg||!pts.length) return;
  const lc = _COLOR[_cls(Math.max(...pts.map(p=>p.pct)), warn_at, stop_at)];
  const refY = GPT + GplotH*(1 - pts[0].dailyAlloc/pts[0].maxY);
  const linePath = _cubicPath(pts);
  const areaPath = linePath+` L${pts[pts.length-1].x},${GPT+GplotH} L${pts[0].x},${GPT+GplotH} Z`;
  svg.innerHTML=`
    <defs><linearGradient id="dg1" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="${lc}" stop-opacity="0.4"/>
      <stop offset="85%" stop-color="${lc}" stop-opacity="0.04"/>
      <stop offset="100%" stop-color="${lc}" stop-opacity="0"/>
    </linearGradient></defs>
    <line x1="${GPL}" y1="${refY}" x2="${GPL+GplotW}" y2="${refY}" stroke="#fff" stroke-opacity="0.07" stroke-width="1" stroke-dasharray="3 3"/>
    <path d="${areaPath}" fill="url(#dg1)"/>
    <path d="${linePath}" fill="none" stroke="${lc}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>
    ${hoverIdx!=null?`<line x1="${pts[hoverIdx].x}" y1="${GPT}" x2="${pts[hoverIdx].x}" y2="${GPT+GplotH}" stroke="#fff" stroke-opacity="0.1" stroke-width="1"/>`:''}
    ${pts.map((p,i)=>{const c=_cls(p.pct,warn_at,stop_at),big=i===hoverIdx;return `<circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${big?5:p.isToday?3.5:2.5}" fill="${p.isToday&&!big?'#58a6ff':_COLOR[c]}" stroke="#161b22" stroke-width="1.5"/>`;}).join('')}
  `;
  const allDays1 = pts[0].allDays, pastKeys1 = pts[0].pastKeys;
  const hoverKey1 = hoverIdx!=null ? pastKeys1[hoverIdx] : null;
  document.getElementById('g-xl1').style.gridTemplateColumns=`repeat(${allDays1.length},1fr)`;
  document.getElementById('g-xl1').innerHTML = _xlabels(allDays1, pastKeys1, hoverKey1);
}

function _drawBurn(pts, hoverIdx, warn_at, stop_at, limit_d7){
  const svg = document.getElementById('g-svg2');
  if(!svg||!pts.length) return;
  const lc  = _COLOR[_cls(pts[pts.length-1].pct, warn_at, stop_at)];
  const maxY= pts[0].maxY;
  const linePath = _cubicPath(pts);
  const yAxis = [0,25,50,75,100].map(pct=>{
    const y = GPT + GplotH*(1 - pct/100*(limit_d7/maxY));
    return `<text x="${GPL-2}" y="${y+3}" fill="#484f58" font-size="8" font-family="-apple-system,sans-serif" text-anchor="end">${pct}%</text>
    <line x1="${GPL}" y1="${y}" x2="${GPL+GplotW}" y2="${y}" stroke="#fff" stroke-opacity="${pct===100?0.14:0.05}" stroke-width="1" stroke-dasharray="${pct===100?'4 4':'2 4'}"/>`;
  }).join('');
  const allDays2 = pts[0].allDays;
  const lastPt = pts[pts.length-1];
  const futureDash = allDays2.length > pts.length
    ? `<line x1="${lastPt.x.toFixed(1)}" y1="${lastPt.y.toFixed(1)}" x2="${_xOf(allDays2[allDays2.length-1], allDays2).toFixed(1)}" y2="${lastPt.y.toFixed(1)}" stroke="#484f58" stroke-width="1.5" stroke-dasharray="3 4" opacity="0.5"/>`
    : '';
  svg.innerHTML=`
    ${yAxis}
    ${futureDash}
    <path d="${linePath}" fill="none" stroke="${lc}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>
    ${hoverIdx!=null?`<line x1="${pts[hoverIdx].x}" y1="${GPT}" x2="${pts[hoverIdx].x}" y2="${GPT+GplotH}" stroke="#fff" stroke-opacity="0.1" stroke-width="1"/>`:''}
    ${pts.map((p,i)=>{const c=_cls(p.pct,warn_at,stop_at),big=i===hoverIdx;return `<circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${big?5:p.isToday?3.5:2.5}" fill="${p.isToday&&!big?'#58a6ff':_COLOR[c]}" stroke="#161b22" stroke-width="1.5"/>`;}).join('')}
  `;
  const pastKeys2 = pts[0].pastKeys;
  const hoverKey2 = hoverIdx!=null ? pastKeys2[hoverIdx] : null;
  document.getElementById('g-xl2').style.gridTemplateColumns=`repeat(${allDays2.length},1fr)`;
  document.getElementById('g-xl2').innerHTML = _xlabels(allDays2, pastKeys2, hoverKey2);
}

function _attachGraphHover(svgId, getPts, calloutId, dayId, valId, getHi, setHi, renderFn, isDaily, warn_at, stop_at){
  const el=document.getElementById(svgId);
  if(!el) return;
  el.addEventListener('mousemove',e=>{
    const pts=getPts(); if(!pts||!pts.length) return;
    const rect=el.getBoundingClientRect();
    const mx=(e.clientX-rect.left)/rect.width*GW;
    let best=0,bestDx=Infinity;
    pts.forEach((p,i)=>{const dx=Math.abs(p.x-mx);if(dx<bestDx){bestDx=dx;best=i;}});
    if(best!==getHi()){
      setHi(best);
      const p=pts[best], c=_cls(p.pct,warn_at,stop_at);
      document.getElementById(calloutId).style.opacity='1';
      document.getElementById(dayId).textContent=p.isToday?'Today':p.label+', '+p.sub;
      const valEl=document.getElementById(valId);
      valEl.textContent = isDaily
        ? _fmtM(p.tok)+' ('+p.pct.toFixed(1)+'% of daily)'
        : _fmtM(p.cum)+' total ('+p.pct.toFixed(1)+'%)';
      valEl.className=c;
      renderFn();
    }
  });
  el.addEventListener('mouseleave',()=>{
    setHi(null);
    document.getElementById(calloutId).style.opacity='0';
    renderFn();
  });
}

let _g1pts=null, _g2pts=null, _g_wa=50, _g_sa=60, _g_ld7=10000000;

function renderGraphs(daily, limit_d7, warn_at, stop_at, seven_day_resets_at, seven_day_pct, windows_d7){
  if(!daily||Object.keys(daily).length===0) return;
  _g_wa=warn_at; _g_sa=stop_at; _g_ld7=limit_d7;
  _g1pts = _buildDayPts(daily, limit_d7, warn_at, stop_at, seven_day_resets_at);
  _g2pts = _buildCumPts(daily, limit_d7, warn_at, stop_at, seven_day_resets_at, windows_d7);
  if(!_g1pts.length || !_g2pts.length) return;

  const peak = Math.max(..._g1pts.map(p=>p.tok));
  const peakPct = _g1pts[0].dailyAlloc ? peak/_g1pts[0].dailyAlloc*100 : 0;
  const peakEl = document.getElementById('g1-peak');
  if(peakEl){ peakEl.textContent=_fmtM(peak); peakEl.className='gc-val '+_cls(peakPct,warn_at,stop_at); }

  // Use official 7-day pct if available, else windows.d7, else cumulative from daily buckets
  const burnPct = seven_day_pct != null ? seven_day_pct
                : (windows_d7 && limit_d7 ? windows_d7/limit_d7*100 : _g2pts[_g2pts.length-1].pct);
  const burnEl = document.getElementById('g2-pct');
  if(burnEl){ burnEl.textContent=burnPct.toFixed(1)+'%'; burnEl.className='gc-val '+_cls(burnPct,warn_at,stop_at); }

  _drawDaily(_g1pts, _g1hi, warn_at, stop_at);
  _drawBurn (_g2pts, _g2hi, warn_at, stop_at, limit_d7);
}

// attach hover once
(function(){
  function reRender(){ if(_g1pts)_drawDaily(_g1pts,_g1hi,_g_wa,_g_sa); if(_g2pts)_drawBurn(_g2pts,_g2hi,_g_wa,_g_sa,_g_ld7); }
  _attachGraphHover('g-svg1',()=>_g1pts,'g1-callout','g1-day','g1-val',()=>_g1hi,v=>{_g1hi=v;},reRender,true,50,60);
  _attachGraphHover('g-svg2',()=>_g2pts,'g2-callout','g2-day','g2-val',()=>_g2hi,v=>{_g2hi=v;},reRender,false,50,60);
})();

refresh();
setInterval(refresh, 15000);
</script>
</body>
</html>"""

# ─── HTTP Server ─────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(SETTINGS_HTML.encode())
            return
        elif self.path == "/api/state":
            self._json(load_state())
        elif self.path == "/api/config":
            self._json(load_config())
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        if self.path == "/api/config":
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            try:
                data = json.loads(body)
                warn = int(data["warn_at"])
                stop = int(data["stop_at"])
                if not (0 < warn < stop <= 100):
                    self.send_response(400); self.end_headers(); return
                cfg = {
                    "warn_at":    warn,
                    "stop_at":    stop,
                    "limit_h5":   int(data.get("limit_h5",   900_000)),
                    "limit_h24":  int(data.get("limit_h24",  2_000_000)),
                    "limit_d7":   int(data.get("limit_d7",   10_000_000)),
                    "limit_d30":  int(data.get("limit_d30",  35_000_000)),
                }
                save_config(cfg)
                self._respond(200, "application/json", b'{"ok":true}')
            except Exception:
                self.send_response(400); self.end_headers()
        elif self.path == "/api/reset":
            with open(STATE_FILE, "w") as f:
                json.dump({"tokens_used": 0, "windows": {}, "last_updated": None}, f, indent=2)
            with open(RATE_FILE, "w") as f:
                json.dump({}, f, indent=2)
            self._respond(200, "application/json", b'{"ok":true}')
        elif self.path == "/api/quit":
            self._respond(200, "application/json", b'{"ok":true}')
            import threading
            threading.Thread(target=rumps.quit_application, daemon=True).start()
        else:
            self.send_response(404); self.end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def _respond(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj):
        self._respond(200, "application/json", json.dumps(obj).encode())

    def log_message(self, *_):
        pass  # silence access logs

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

    def _tick(self, _):
        config = load_config()
        state  = load_state()
        warn   = config.get("warn_at", 50)
        stop   = config.get("stop_at", 60)

        # Prefer official rate-limit % from Claude Code's statusLine JSON.
        # Falls back to token-counting when statusLine data isn't present
        # (first message of session, or non-Pro plan without rate_limits).
        official_pct = state.get("official_pct")
        resets_at    = state.get("resets_at")
        now_ts       = datetime.now(timezone.utc).timestamp()

        # Detect window transitions: when resets_at changes, the first
        # official_pct written alongside it still carries the OLD window's
        # number — discard it so we don't flash the previous high value.
        new_window = (resets_at is not None and
                      self._last_resets_at is not None and
                      resets_at != self._last_resets_at)
        if resets_at is not None:
            self._last_resets_at = resets_at

        # Also discard if window has expired and hook hasn't fired yet
        reset_expired = bool(resets_at and now_ts > resets_at)
        if new_window or reset_expired:
            official_pct = None

        if official_pct is not None and official_pct > 0:
            pct   = min(100.0, float(official_pct))
            total = 100
            used  = pct
        elif new_window or reset_expired:
            # JSONL h5 is a rolling window — inflated right after billing reset
            pct   = 0.0
            total = config.get("limit_h5", 2_340_000)
            used  = 0
        else:
            total = config.get("limit_h5", 2_340_000)
            used  = (state.get("windows", {}).get("h5") or state.get("tokens_used") or 0)
            pct   = min(100.0, used / total * 100) if total else 0.0

        self._in_danger = pct >= stop
        if pct != self._last_pct or warn != self._warn or stop != self._stop:
            icon_path, use_template = _write_icon(pct, warn, stop)
            if icon_path:
                self.icon     = icon_path
                self.template = use_template
                # Title: clean percentage; badge only on threshold
                if pct >= stop:
                    self.title = f"{pct:.0f}% ⛔"
                elif pct >= warn:
                    self.title = f"{pct:.0f}% ⚠"
                else:
                    self.title = f"{pct:.0f}%"
            else:
                # PIL unavailable — unicode bar fallback
                filled = round(pct / 100 * 10)
                bar    = "█" * filled + "░" * (10 - filled)
                suffix = " ⛔" if pct >= stop else (" ⚠" if pct >= warn else "")
                self.title = f"▕{bar}▏{pct:.0f}%{suffix}"
        if official_pct is not None:
            tok_used = (state.get("windows", {}).get("h5") or state.get("tokens_used") or 0)
            self._usage_item.title = f"5h: {pct:.1f}%  ({tok_used:,} tokens)"
        else:
            self._usage_item.title = f"Used: {used:,} / {total:,}  ({pct:.1f}%)"
        lu = state.get("last_updated")
        if lu:
            try:
                dt = datetime.fromisoformat(lu)
                self._updated_item.title = f"Updated: {dt.strftime('%H:%M:%S')}"
            except Exception:
                pass

        # Threshold crossing alerts (only on crossing, not every tick)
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
        """Toggles danger-state pulse every 1.5 s without a full data reload."""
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
        with open(STATE_FILE, "w") as f:
            json.dump({"tokens_used": 0, "tokens_left": None,
                       "last_updated": None}, f, indent=2)
        self._last_pct = -1.0
        self._tick(None)


if __name__ == "__main__":
    if not os.path.exists(CONFIG_FILE):
        save_config(DEFAULT_CONFIG)
    TrackerApp().run()

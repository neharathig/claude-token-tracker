"""The menu bar's activity ring."""
import io as _io
import math as _math
import os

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

_DIR = os.path.dirname(os.path.abspath(__file__))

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


ICON_SLOT  = [os.path.join(_DIR, "_icon_a.png"),
              os.path.join(_DIR, "_icon_b.png")]
_icon_flip = [0]

def write_icon(pct, warn_at, stop_at):
    if not HAS_PIL:
        return None, False
    img, use_template = _make_ring_icon(pct, warn_at, stop_at)
    idx  = _icon_flip[0]
    path = ICON_SLOT[idx]
    _icon_flip[0] = 1 - idx
    img.save(path, "PNG")
    return path, use_template

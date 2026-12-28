#!/usr/bin/env python3
"""Claude Token Tracker — the macOS menu bar app. It also starts the dashboard."""
import json
import os
import subprocess
import threading
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer

import rumps

import remote_devices as remote
import ring_icon
import tracker_data as data
from dashboard_server import Handler

WEEK_SECONDS    = 7 * 86400
MIN_LIMIT_DRIFT = 0.01      # ignore recalculated limits that moved less than 1%

# ─── Menu bar text and alerts ────────────────────────────────────────────────

def tokens_h5(state):
    return state.get("windows", {}).get("h5") or state.get("tokens_used") or 0

def read_usage(config, state, now_ts, new_window):
    """
    Returns (percent, used, total, is_official). Window expiry comes first, then
    Anthropic's own percentage, then the token count from the logs. An official 0.0
    is a real reading (fresh window), not "no data".
    """
    official_pct = state.get("official_pct")
    resets_at    = state.get("resets_at")
    limit        = config.get("limit_h5", data.DEFAULT_CONFIG["limit_h5"])
    if new_window or bool(resets_at and now_ts > resets_at):
        return 0.0, 0, limit, False
    if official_pct is not None:
        pct = min(100.0, float(official_pct))
        return pct, pct, 100, True
    used = tokens_h5(state)
    return (min(100.0, used / limit * 100) if limit else 0.0), used, limit, False

def threshold_mark(pct, warn, stop):
    return " ⛔" if pct >= stop else (" ⚠" if pct >= warn else "")

def text_bar_title(pct, warn, stop):
    """Used when the ring icon can't be drawn."""
    filled = round(pct / 100 * 10)
    return f"▕{'█' * filled}{'░' * (10 - filled)}▏{pct:.0f}%{threshold_mark(pct, warn, stop)}"

def updated_text(state, now_ts):
    """'Updated … ago' from the newer of the token scan and the official reading."""
    stamps = []
    for key in ("last_updated", "updated_at"):
        try:
            stamps.append(datetime.fromisoformat(state[key]).timestamp())
        except Exception:
            pass  # that source hasn't written yet
    if not stamps:
        return None
    mins = max(0, int((now_ts - max(stamps)) // 60))
    if mins < 1:
        return "Updated just now"
    return f"Updated {mins} min ago" if mins < 60 else f"Updated {mins // 60}h {mins % 60}m ago"

def notify_crossings(last_pct, pct, warn, stop, used, limit):
    """Sound and notification when usage first crosses a threshold (-1: no reading yet)."""
    detail = f"Used {used:,} of {limit:,} tokens"
    if 0 <= last_pct < warn <= pct:
        subprocess.Popen(["afplay", "/System/Library/Sounds/Glass.aiff"])
        rumps.notification("⚡ Token Warning", f"Reached {warn}% of 5-hour budget", detail)
    if 0 <= last_pct < stop <= pct:
        subprocess.Popen(["afplay", "/System/Library/Sounds/Basso.aiff"])
        rumps.notification("🛑 Reserve Budget Engaged",
                           f"Exceeded {stop}% — {100 - stop}% reserve remaining", detail)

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
        self._warn          = data.DEFAULT_CONFIG["warn_at"]
        self._stop          = data.DEFAULT_CONFIG["stop_at"]
        self._last_resets_at = None
        self.icon        = None
        self.template    = True
        self._start_server()
        rumps.Timer(self._tick, 3).start()
        self._tick(None)

    def _start_server(self):
        srv = ThreadingHTTPServer(("localhost", data.PORT), Handler)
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
        db = remote.device_buckets_for(state, config)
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
        data.save_config(limits)  # only these keys: `config` may be out of date by now
        return config

    def _tick(self, _):
        config = data.load_config()
        state  = data.load_state()
        config = self._sync_shared_limits(config, state)
        warn   = config.get("warn_at", 50)
        stop   = config.get("stop_at", 60)

        resets_at  = state.get("resets_at")
        now_ts     = datetime.now(timezone.utc).timestamp()
        new_window = (resets_at is not None and
                      self._last_resets_at is not None and
                      resets_at != self._last_resets_at)
        if resets_at is not None:
            self._last_resets_at = resets_at
        pct, used, total, has_official = read_usage(config, state, now_ts, new_window)

        self._in_danger = pct >= stop
        if pct != self._last_pct or warn != self._warn or stop != self._stop:
            icon_path, use_template = ring_icon.write_icon(pct, warn, stop)
            if icon_path:
                self.icon     = icon_path
                self.template = use_template
                self.title    = f"{pct:.0f}%{threshold_mark(pct, warn, stop)}"
            else:
                self.title = text_bar_title(pct, warn, stop)

        if has_official:
            self._usage_item.title = f"5h: {pct:.1f}%  ({tokens_h5(state):,} tokens)"
        else:
            self._usage_item.title = f"Used: {used:,} / {total:,}  ({pct:.1f}%)"
        updated = updated_text(state, now_ts)
        if updated:
            self._updated_item.title = updated

        notify_crossings(self._last_pct, pct, warn, stop, tokens_h5(state),
                         config.get("limit_h5", data.DEFAULT_CONFIG["limit_h5"]))
        self._warn     = warn
        self._stop     = stop
        self._last_pct = pct

    def _pulse_tick(self, _):
        if not self._in_danger:
            return
        icon_path, use_template = ring_icon.write_icon(
            self._last_pct,
            self._warn,
            self._stop,
        )
        if icon_path:
            self.icon     = icon_path
            self.template = use_template

    def _open_settings(self, _):
        subprocess.Popen(["open", f"http://localhost:{data.PORT}"])

    def _reset(self, _):
        sf = data.local_state_path()
        with open(sf, "w") as f:
            json.dump({"tokens_used": 0, "tokens_left": None,
                       "last_updated": None}, f, indent=2)
        self._last_pct = -1.0
        self._tick(None)


if __name__ == "__main__":
    if not os.path.exists(data.CONFIG_FILE):
        data.save_config(data.DEFAULT_CONFIG)
    # Menu bar only: no Python icon in the Dock.
    from AppKit import NSApplication, NSApplicationActivationPolicyAccessory
    NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    TrackerApp().run()

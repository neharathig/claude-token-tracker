"""The dashboard's web server."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler

import rumps

import admin_web
import remote_devices as remote
import tracker_data as data

# Used only when a settings request leaves a limit out; the dashboard sends all four.
# These don't match DEFAULT_CONFIG; kept as they were.
POST_FALLBACK_LIMITS = {"limit_h5": 900_000, "limit_h24": 2_000_000,
                        "limit_d7": 10_000_000, "limit_d30": 35_000_000}

with open(os.path.join(data.BASE_DIR, "dashboard.html"), encoding="utf-8") as _page:
    SETTINGS_HTML = _page.read()


def settings_from_request(request, warn, stop, existing):
    """
    The settings the dashboard may change. gists and registry_gist_id belong to hook.py,
    so they aren't listed and save_config leaves them alone.
    """
    limits = {k: int(request.get(k, fallback)) for k, fallback in POST_FALLBACK_LIMITS.items()}
    return {
        "warn_at":    warn,
        "stop_at":    stop,
        **limits,
        "github_pat": str(request.get("github_pat", existing.get("github_pat", ""))),
        "devices":    dict(request.get("devices", existing.get("devices", {}))),
        "multi_user": bool(request.get("multi_user", existing.get("multi_user", False))),
    }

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
            state  = data.load_state()
            config = data.load_config()
            state["device_buckets"] = remote.device_buckets_for(state, config)
            state["device_names"]   = remote.device_names_for(config)
            self._json(state)
        elif self.path == "/api/config":
            self._json(data.load_config())
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        if not self._is_local():
            return
        if admin_web.handle(self):
            return
        action = {"/api/config": self._save_settings,
                  "/api/reset":  self._reset_usage,
                  "/api/quit":   self._quit}.get(self.path)
        if action:
            action()
        else:
            self.send_response(404); self.end_headers()

    def _save_settings(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        try:
            request = json.loads(body)
            warn = int(request["warn_at"])
            stop = int(request["stop_at"])
            if not (0 < warn < stop <= 100):
                self.send_response(400); self.end_headers(); return
            # Graphs group usage by label, so two devices can't share one.
            if admin_web.has_duplicates(dict(request.get("devices", {})).values()):
                self._respond(409, "application/json",
                              json.dumps({"error": admin_web.NAME_TAKEN}).encode())
                return
            data.save_config(settings_from_request(request, warn, stop, data.load_config()))
            remote.forget()  # a new token or label takes effect promptly
            self._respond(200, "application/json", b'{"ok":true}')
        except Exception as e:
            data.log(f"settings request rejected: {type(e).__name__}")
            self.send_response(400); self.end_headers()

    def _reset_usage(self):
        with open(data.local_state_path(), "w") as f:
            json.dump({"tokens_used": 0, "windows": {}, "last_updated": None}, f, indent=2)
        with open(data.RATE_FILE, "w") as f:
            json.dump({}, f, indent=2)
        self._respond(200, "application/json", b'{"ok":true}')

    def _quit(self):
        self._respond(200, "application/json", b'{"ok":true}')
        threading.Thread(target=rumps.quit_application, daemon=True).start()

    def _respond(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj):
        self._respond(200, "application/json", json.dumps(obj).encode())

    def log_message(self, *_):
        pass

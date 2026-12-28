"""Admin card for the dashboard: its HTML and the /admin/* routes."""
import json, os, secrets, time

import admin_core as core
from limits import DEFAULT_MARGIN, WINDOWS, Device, Limit

SESSION_SECONDS = 30 * 60
MAX_NAME_LENGTH = 40
MIN_PASSWORD    = 8
MARGIN_RANGE    = (1.0, 30.0)  # warning margin, in percentage points
LOGIN_DELAY     = 1            # seconds, slows password guessing
_sessions = {}  # token -> expiry
_HTML = os.path.join(core.BASE_DIR, "admin_card.html")
_MARKER = "<!-- Admin -->"


NAME_TAKEN = "This name is already taken. Try another name."


def has_duplicates(names):
    """Ignores case and surrounding spaces."""
    keys = [n.strip().casefold() for n in names]
    return len(keys) != len(set(keys))


def inject(page):
    """Add the admin button and its hidden panel under the title. On any problem, serve the page unchanged."""
    try:
        if not core.IS_MAC:
            return page
        with open(_HTML, encoding="utf-8") as f:
            return page.replace(_MARKER, f.read() + "\n  " + _MARKER, 1)
    except Exception:
        return page


def handle(req):
    """Serve /admin/* requests. Returns False for every other path."""
    if not req.path.startswith("/admin/"):
        return False
    port = req.server.server_address[1]
    hosts = {f"localhost:{port}", f"127.0.0.1:{port}"}
    origin = req.headers.get("Origin")
    # Refuse other websites (Origin) and DNS rebinding (Host).
    if (not core.IS_MAC or req.headers.get("Host") not in hosts
            or (origin and origin not in {f"http://{h}" for h in hosts})):
        return _send(req, 403, {"error": "Not allowed"})
    try:
        body = {}
        if req.command == "POST":
            if req.headers.get("Content-Type") != "application/json":
                return _send(req, 415, {"error": "JSON only"})
            body = json.loads(req.rfile.read(int(req.headers.get("Content-Length", 0))))
        code, payload = route(req.command, req.path, body,
                              req.headers.get("X-Admin-Token", ""))
    except Exception as e:
        core.hook.log(f"admin: {req.path} failed: {e}")
        code, payload = 500, {"error": "Could not reach GitHub or save. Try again."}
    return _send(req, code, payload)


def _send(req, code, payload):
    req.send_response(code)
    req.send_header("Content-Type", "application/json")
    req.send_header("Cache-Control", "no-store")
    req.end_headers()
    req.wfile.write(json.dumps(payload).encode())
    return True


def _new_session():
    token = secrets.token_urlsafe(32)
    _sessions[token] = time.time() + SESSION_SECONDS
    return token


def _new_device(host, os_name):
    """A device nobody has configured yet: listed, with both limits off."""
    labels = core.read_json(core.CONFIG_FILE).get("devices", {})
    return Device(labels.get(host, host), os_name)


def _known_devices(data):
    """Every device seen in the policy, usage reports, or multi-device sync."""
    found = {h: r.get("os", "") for h, r in data.get("reports", {}).items()}
    found[core.HOST] = "Darwin"
    cfg = core.read_json(core.CONFIG_FILE)
    for h in list(cfg.get("devices", {})) + list(cfg.get("gists", {})):
        found.setdefault(h, "")
    registry_id = cfg.get("registry_gist_id")
    if registry_id:
        try:
            files = core.client().files(registry_id)
            registry = json.loads(files["claude_tracker_registry.json"]["content"])
            for h in registry.get("devices", {}):
                found.setdefault(h, "")
        except Exception as e:
            core.hook.log(f"admin: device registry unreadable: {e}")
    # A renamed computer shows up in multi-device sync under its new name: same device.
    for device, report in data.get("reports", {}).items():
        if report.get("hostname") not in (None, device):
            found.pop(report["hostname"], None)
    return found


def _view(data):
    policy, now = data["policy"], time.time()
    data["reports"][core.HOST] = core.make_report(data["reports"], now)
    usage = core.device_usage(data["reports"], now)
    devices = []
    for host, os_name in sorted(_known_devices(data).items()):
        stored = policy["devices"].get(host)
        device = Device.from_dict(stored) if stored else _new_device(host, os_name)
        # A device that has reported knows its own OS; .local hostnames are Macs.
        device.os = os_name or device.os or ("Darwin" if host.endswith(".local") else "")
        devices.append({**device.to_dict(), "host": host,
                        "used": {w.key: round(usage.get(host, {}).get(w.key, 0), 1) for w in WINDOWS},
                        "reporting": host in data["reports"]})
    return {"margin": policy.get("margin", DEFAULT_MARGIN), "devices": devices,
            "readings": core.current_readings(data["reports"], now),
            "version": policy.get("updated_at")}


def _from_form(entry):
    """(host, Device) from what the admin page sent, with values forced into range."""
    host, os_name = str(entry["host"]), str(entry.get("os", ""))
    limits = {w.key: Limit(bool(entry[w.key]["on"]),
                           max(0.0, min(100.0, float(entry[w.key]["limit"])))) for w in WINDOWS}
    name = str(entry["name"]).strip()[:MAX_NAME_LENGTH] or entry["host"]
    admin = bool(entry.get("admin")) and entry.get("os") == "Darwin"  # admins are Macs
    return host, Device(name, os_name, admin, limits)


def _info(data, policy, is_admin, body, session):
    if _sessions.get(session, 0) > time.time() and is_admin:
        return 200, {"mode": "admin", **_view(data)}
    return 200, {"mode": "login" if policy.get("admin") else "setup"}


def _setup(data, policy, is_admin, body, session):
    """Create the admin account; this Mac becomes the first admin."""
    if policy.get("admin"):
        return 409, {"error": "An admin already exists. Sign in instead."}
    admin_id, password = str(body.get("id", "")).strip(), str(body.get("password", ""))
    if not admin_id or len(password) < MIN_PASSWORD:
        return 400, {"error": "Enter an ID and a password of at least %d characters." % MIN_PASSWORD}
    salt = secrets.token_hex(16)
    first = _new_device(core.HOST, "Darwin")
    first.admin = True
    core.save_policy(data.get("gist_id"), {
        "admin": {"id": admin_id, "salt": salt, "hash": core.hash_password(password, salt)},
        "margin": DEFAULT_MARGIN, "devices": {core.HOST: first.to_dict()}})
    return 200, {"token": _new_session()}


def _login(data, policy, is_admin, body, session):
    if not core.check_login(policy, str(body.get("id", "")), str(body.get("password", ""))):
        time.sleep(LOGIN_DELAY)
        return 401, {"error": "Wrong ID or password."}
    if not is_admin:
        return 403, {"error": "This Mac is not an admin. Add it from an existing admin Mac."}
    return 200, {"token": _new_session()}


def _save(data, policy, is_admin, body, session):
    if body.get("version") != policy.get("updated_at"):
        return 409, {"error": "These limits were changed somewhere else. Press Refresh, then try again."}
    devices = dict(_from_form(entry) for entry in body["devices"])
    if has_duplicates(d.name for d in devices.values()):
        return 409, {"error": NAME_TAKEN}
    if not any(d.admin for d in devices.values()):
        return 400, {"error": "At least one Mac must stay admin."}
    low, high = MARGIN_RANGE
    policy["devices"] = {host: d.to_dict() for host, d in devices.items()}
    policy["margin"] = max(low, min(high, float(body["margin"])))
    core.save_policy(data["gist_id"], policy)
    return 200, {"ok": True}


def _logout(data, policy, is_admin, body, session):
    _sessions.pop(session, None)
    return 200, {"ok": True}


# (method, path): (handler, needs a signed-in admin)
ROUTES = {
    ("GET",  "/admin/info"):   (_info,   False),
    ("POST", "/admin/setup"):  (_setup,  False),
    ("POST", "/admin/login"):  (_login,  False),
    ("POST", "/admin/save"):   (_save,   True),
    ("POST", "/admin/logout"): (_logout, True),
}


def route(method, path, body, session):
    if not core.token():
        return 409, {"error": "Turn on Multi-Device Sync and save a GitHub token first."}
    data = core.fetch()
    if not data.get("online"):
        return 503, {"error": "GitHub is unreachable, so admin settings can't be loaded."}
    policy = data.get("policy") or {}
    is_admin = bool((policy.get("devices") or {}).get(core.HOST, {}).get("admin"))

    handler, signed_in_only = ROUTES.get((method, path), (None, True))
    if signed_in_only and (_sessions.get(session, 0) <= time.time() or not is_admin):
        return 401, {"error": "Sign in again."}
    if not handler:
        return 404, {"error": "Not found"}
    return handler(data, policy, is_admin, body, session)

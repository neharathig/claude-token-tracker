"""app.py: data merging, icon, menu bar updates and the dashboard server."""
import json, os, threading, time, unittest, urllib.error, urllib.request
from datetime import datetime
from http.server import HTTPServer
from types import SimpleNamespace
from unittest import mock

from tests import support
if support.app is None:
    raise unittest.SkipTest("menu bar app needs macOS")
from tests.support import TempCase, app
import tracker_data as data
import remote_devices as remote
import dashboard_server
import ring_icon
import admin_web
from tests.support import hook


class Data(TempCase):
    def test_config_defaults_and_save(self):
        self.assertEqual(data.load_config(), data.DEFAULT_CONFIG)
        data.save_config({"warn_at": 33})
        self.assertEqual(data.load_config()["warn_at"], 33)

    def test_state_merges_rate_file(self):
        self.write(self.state, {"tokens_used": 1})
        self.write(self.rate, {"official_pct": 9})
        self.assertEqual(data.load_state(), {"tokens_used": 1, "official_pct": 9})

    def test_device_buckets_add_other_devices_only_when_enabled(self):
        remote.cache["device_buckets"] = {"2026-01-01": {"Win": 5}}
        state = {"daily_buckets": {"2026-01-01": 3, "2026-01-02": 0}}
        config = {"devices": {data.LOCAL_HOSTNAME: "Mac"}}
        self.assertEqual(remote.device_buckets_for(state, config), {"2026-01-01": {"Mac": 3}})
        self.assertEqual(remote.device_buckets_for(state, {**config, "multi_user": True}),
                         {"2026-01-01": {"Mac": 3, "Win": 5}})

    def test_shared_limit_uses_all_devices(self):
        day = datetime.now().strftime("%Y-%m-%d")
        remote.cache["device_buckets"] = {day: {"Win": 300}}
        state = {"seven_day_pct": 10, "windows": {"d7": 700}, "daily_buckets": {day: 700}}
        config = app.TrackerApp._sync_shared_limits(None, {"multi_user": True}, state)
        self.assertEqual(config["limit_d7"], 10000)

    def test_icon_alternates_between_two_files(self):
        first, _ = ring_icon.write_icon(10, 50, 60)
        second, _ = ring_icon.write_icon(70, 50, 60)
        self.assertNotEqual(first, second)
        self.assertTrue(os.path.getsize(first) and os.path.getsize(second))


    def test_broken_config_is_logged_and_missing_one_is_not(self):
        data.load_config()
        self.assertFalse(os.path.exists(hook.DEBUG_FILE))
        with open(self.config, "w") as f:
            f.write("{broken")
        self.assertEqual(data.load_config(), data.DEFAULT_CONFIG)
        with open(hook.DEBUG_FILE) as f:
            self.assertIn("config.json unreadable", f.read())


class MenuBar(TempCase):
    def tick(self, pct, resets_in=3600, last=0.0):
        """Run one menu bar refresh, given the percentage shown before it."""
        self.write(self.rate, {"official_pct": pct, "resets_at": time.time() + resets_in})
        data._file_cache.update(state=None)
        item = lambda: SimpleNamespace(title="")
        me = SimpleNamespace(_last_pct=last, _last_resets_at=None, _warn=50, _stop=60,
                             _usage_item=item(), _updated_item=item(),
                             _sync_shared_limits=lambda c, s: c)
        with mock.patch.object(app.ring_icon, "write_icon", return_value=("icon", False)), \
                mock.patch.object(app.rumps, "notification") as notify, \
                mock.patch.object(app.subprocess, "Popen"):
            app.TrackerApp._tick(me, None)
        return me, notify.call_count

    def test_title_and_notifications_follow_thresholds(self):
        for pct, title, alerts in [(10, "10%", 0), (55, "55% ⚠", 1), (80, "80% ⛔", 2)]:
            me, count = self.tick(pct)
            self.assertEqual((me.title, count), (title, alerts))

    def test_no_repeat_alert_above_threshold(self):
        self.assertEqual(self.tick(80, last=75.0)[1], 0)

    def test_expired_window_shows_zero(self):
        self.assertEqual(self.tick(90, resets_in=-10, last=90.0)[0].title, "0%")


class Server(TempCase):
    def setUp(self):
        super().setUp()
        server = HTTPServer(("localhost", 0), dashboard_server.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://localhost:{server.server_address[1]}"

    def call(self, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            self.url + path, data=data,
            headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, response.read().decode(), response.headers
        except urllib.error.HTTPError as e:
            return e.code, "", e.headers

    def test_dashboard_has_graphs_settings_and_admin(self):
        page = self.call("/")[1]
        for text in ("Daily Usage", "7-Day Burn", "Multi-Device Sync"):
            self.assertIn(text, page)
        self.assertEqual("Admin: Device Limits" in page, admin_web.core.IS_MAC)
        if admin_web.core.IS_MAC:  # admin stays hidden until its button is pressed
            self.assertIn('id="adm-card" style="border-color:#1f6feb" hidden', page)

    def test_saving_settings_keeps_hidden_fields(self):
        self.write(self.config, {"gists": {"h": "id"}, "registry_gist_id": "r"})
        self.assertEqual(self.call("/api/config", {"warn_at": 40, "stop_at": 70})[0], 200)
        saved = self.read(self.config)
        self.assertEqual((saved["warn_at"], saved["gists"], saved["registry_gist_id"]),
                         (40, {"h": "id"}, "r"))

    def test_invalid_thresholds_rejected(self):
        self.assertEqual(self.call("/api/config", {"warn_at": 70, "stop_at": 60})[0], 400)

    def test_duplicate_device_labels_are_not_saved(self):
        body = {"warn_at": 40, "stop_at": 70, "devices": {"a": "Neha", "b": "neha "}}
        self.assertEqual(self.call("/api/config", body)[0], 409)
        self.assertFalse(os.path.exists(self.config))

    def test_other_websites_are_refused(self):
        self.write(self.config, {"github_pat": "secret"})
        for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"},
                        {"Host": "evil.example"}):
            self.assertEqual(self.call("/api/config", headers=headers)[0], 403, headers)
            self.assertEqual(self.call("/api/reset", {}, headers)[0], 403, headers)
        status, _, response = self.call("/api/config", headers={"Origin": self.url})
        self.assertEqual(status, 200)
        self.assertIsNone(response.get("Access-Control-Allow-Origin"))


if __name__ == "__main__":
    unittest.main()

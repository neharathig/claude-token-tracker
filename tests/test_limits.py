"""Per-device limits: usage split, admin routes and the blocking hook."""
import time, unittest
from unittest import mock

from tests.support import (FakeGitHub, TempCase, admin_core as core, admin_web,
                           install_limits, limit_hook)
from limits import Device, Limit


def report(tokens, pct=40, resets_in=3600):
    return {"tokens": {"h5": tokens},
            "readings": {"h5": {"pct": pct, "resets_at": time.time() + resets_in}}}


class Split(TempCase):
    def test_account_percentage_is_shared_by_tokens(self):
        usage = core.device_usage({"a": report(100), "b": report(300)}, time.time())
        self.assertEqual((usage["a"]["h5"], usage["b"]["h5"]), (10, 30))

    def test_expired_window_counts_as_zero(self):
        usage = core.device_usage({"a": report(100, resets_in=-10)}, time.time())
        self.assertEqual(usage["a"]["h5"], 0)

    def test_status_boundaries(self):
        limit = Limit(True, 30)
        for used, expected in [(24.9, "ok"), (25, "warning"), (29.9, "warning"), (30, "blocked")]:
            self.assertEqual(limit.status(used, 5), expected, used)
        self.assertEqual(Limit(False, 30).status(99, 5), "off")

    def test_device_survives_a_round_trip_to_storage(self):
        stored = {"name": "Neha", "os": "Darwin", "admin": True,
                  "h5": {"on": True, "limit": 40.0}, "d7": {"on": False, "limit": 30}}
        self.assertEqual(Device.from_dict(stored).to_dict(), stored)


class DeviceId(TempCase):
    def test_survives_a_computer_rename(self):
        path = self.dir + "/device_id"
        with mock.patch.object(core.socket, "gethostname", return_value="old-name"):
            self.assertEqual(core.device_id(path), "old-name")
        with mock.patch.object(core.socket, "gethostname", return_value="new-name"):
            self.assertEqual(core.device_id(path), "old-name")


class Base(TempCase):
    def setUp(self):
        super().setUp()
        self.github = FakeGitHub()
        patcher = mock.patch("urllib.request.urlopen", self.github)
        patcher.start()
        self.addCleanup(patcher.stop)
        now = time.time()
        self.write(self.config, {"github_pat": "fake", "multi_user": True})
        self.write(self.rate, {"official_pct": 40, "resets_at": now + 3600,
                               "seven_day_pct": 50, "seven_day_resets_at": now + 86400})
        self.log_usage((5, 300))


class Admin(Base):
    def setUp(self):
        super().setUp()
        mac = mock.patch.object(core, "IS_MAC", True)
        mac.start()
        self.addCleanup(mac.stop)

    def create(self):
        code, out = admin_web.route("POST", "/admin/setup",
                                    {"id": "boss", "password": "test-pass-1"}, "")
        self.assertEqual(code, 200)
        return out["token"]

    def test_setup_once_with_strong_enough_password(self):
        self.assertEqual(admin_web.route("GET", "/admin/info", {}, "")[1]["mode"], "setup")
        self.assertEqual(admin_web.route("POST", "/admin/setup",
                                         {"id": "a", "password": "short"}, "")[0], 400)
        self.create()
        self.assertNotIn("test-pass-1", str(self.github.gists))
        self.assertEqual(admin_web.route("POST", "/admin/setup",
                                         {"id": "b", "password": "test-pass-2"}, "")[0], 409)

    def test_login_session_and_save(self):
        token = self.create()
        with mock.patch.object(admin_web.time, "sleep"):
            self.assertEqual(admin_web.route("POST", "/admin/login",
                                             {"id": "boss", "password": "wrong"}, "")[0], 401)
        view = admin_web.route("GET", "/admin/info", {}, token)[1]
        self.assertEqual(view["devices"][0]["used"], {"h5": 40.0, "d7": 50.0})
        save = {"devices": view["devices"], "margin": 5, "version": view["version"]}
        self.assertEqual(admin_web.route("POST", "/admin/save", save, "bad")[0], 401)
        view["devices"][0]["name"] = "Shanku"
        self.assertEqual(admin_web.route("POST", "/admin/save", save, token)[0], 200)
        [gist] = self.github.gists.values()
        self.assertIn("Shanku", gist[core.POLICY_FILE]["content"])
        self.assertEqual(admin_web.route("POST", "/admin/save", save, token)[0], 409)  # stale
        save["version"] = admin_web.route("GET", "/admin/info", {}, token)[1]["version"]
        view["devices"][0]["admin"] = False  # last admin can't be removed
        self.assertEqual(admin_web.route("POST", "/admin/save", save, token)[0], 400)
        admin_web.route("POST", "/admin/logout", {}, token)
        self.assertEqual(admin_web.route("GET", "/admin/info", {}, token)[1]["mode"], "login")

    def test_duplicate_names_are_refused(self):
        token = self.create()
        device = admin_web.route("GET", "/admin/info", {}, token)[1]["devices"][0]
        twin = {**device, "host": "other", "name": f" {device['name'].upper()} "}
        version = admin_web.route("GET", "/admin/info", {}, token)[1]["version"]
        code, out = admin_web.route("POST", "/admin/save",
                                    {"devices": [device, twin], "margin": 5,
                                     "version": version}, token)
        self.assertEqual((code, out["error"]), (409, admin_web.NAME_TAKEN))

    def test_renamed_computer_is_not_listed_twice(self):
        self.write(self.config, {"github_pat": "fake", "gists": {"new-name": "x"}})
        data = {"reports": {core.HOST: {"hostname": "new-name"}}}
        self.assertNotIn("new-name", admin_web._known_devices(data))

    def test_only_macs_can_be_admin(self):
        rules = {"h5": {"on": True, "limit": 500}, "d7": {"on": False, "limit": -1}}
        out = admin_web._from_form({"host": "w", "name": "", "os": "Windows",
                                    "admin": True, **rules})[1]
        self.assertEqual((out.admin, out.name, out.limits["h5"].percent, out.limits["d7"].percent),
                         (False, "w", 100, 0))


class Hook(Base):
    def prompt(self, limit, on=True, text="hi", event="UserPromptSubmit"):
        core.save_policy(core.read_json(core.CACHE_FILE).get("gist_id"), {"margin": 5, "devices": {core.HOST: {
            "h5": {"on": on, "limit": limit}, "d7": {"on": False, "limit": 30}}}})
        return self.run_main(limit_hook, {"hook_event_name": event, "prompt": text})

    def test_allows_warns_and_blocks(self):
        code, out, err = self.prompt(60)
        self.assertEqual((code, out, err), (0, "", ""))
        code, out, _ = self.prompt(44)
        self.assertEqual(code, 0)
        self.assertIn("Token warning", out)
        code, _, err = self.prompt(40)
        self.assertEqual(code, 2)
        self.assertIn("Blocked", err)

    def test_slash_commands_stop_events_and_disabled_limits_pass(self):
        self.assertEqual(self.prompt(0, text="/usage")[0], 0)
        self.assertEqual(self.prompt(0, event="Stop")[0], 0)
        self.assertEqual(self.prompt(0, on=False)[0], 0)

    def test_custom_slash_commands_are_blocked(self):
        for text in ("/deploy now", "/usage-report", "  /compact"):
            self.assertEqual(self.prompt(0, text=text)[0], 2, text)

    def test_still_blocks_when_github_is_down(self):
        self.prompt(10)
        with mock.patch("urllib.request.urlopen", side_effect=OSError):
            code = self.run_main(limit_hook, {"hook_event_name": "UserPromptSubmit"})[0]
        self.assertEqual(code, 2)

    def test_without_token_does_nothing(self):
        self.write(self.config, {})
        self.assertEqual(self.run_main(limit_hook, {})[0], 0)


class Speed(Base):
    def test_unchanged_logs_are_not_parsed_again(self):
        first = core.recent_rows(0)
        with mock.patch.object(core.hook, "parse_file") as parse:
            self.assertEqual(core.recent_rows(0), first)
        parse.assert_not_called()
        self.log_usage((5, 300), (1, 20))  # the file grew
        self.assertEqual(sum(tok for _, tok in core.recent_rows(0)), 320)

    def test_unchanged_report_is_not_uploaded_again(self):
        core.save_policy("", {"devices": {}})
        core.publish(core.fetch())
        data = core.fetch()
        with mock.patch.object(core, "client") as client:
            core.publish(data)
        client.assert_not_called()


class Installer(TempCase):
    def test_adds_once_keeps_existing_and_removes(self):
        settings = install_limits.SETTINGS
        self.write(self.config, {"github_pat": "fake"})
        self.write(settings, {"statusLine": {"command": "mine"}, "hooks": {"Stop": [
            {"hooks": [{"command": "'py' '/x/hook.py' || true"}]}]}})
        with mock.patch("sys.argv", ["install_limits.py"]), mock.patch("builtins.print"):
            install_limits.main()
            install_limits.main()
        data = self.read(settings)
        commands = [h["command"] for e in data["hooks"]["Stop"] for h in e["hooks"]]
        self.assertEqual(sum("limit_hook.py" in c for c in commands), 1)
        self.assertEqual(len(commands), 2)
        background = [h.get("async") for e in data["hooks"]["Stop"] for h in e["hooks"]
                      if "limit_hook.py" in h["command"]]
        self.assertEqual(background, [True])
        self.assertEqual(data["statusLine"], {"command": "mine"})
        with mock.patch("sys.argv", ["x", "--remove"]), mock.patch("builtins.print"):
            install_limits.main()
        self.assertNotIn("limit_hook.py", str(self.read(settings)))


if __name__ == "__main__":
    unittest.main()

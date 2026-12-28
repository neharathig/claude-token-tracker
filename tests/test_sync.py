"""Multi-device sync: hook.py uploads this device, app.py reads the others."""
import json, unittest
from unittest import mock

from tests.support import FakeGitHub, TempCase, app, hook
import tracker_data as data
import remote_devices as remote

STATE = {"daily_buckets": {"2026-01-01": 7, "2026-01-02": 0}}


class Sync(TempCase):
    def setUp(self):
        super().setUp()
        self.github = FakeGitHub()
        patcher = mock.patch("urllib.request.urlopen", self.github)
        patcher.start()
        self.addCleanup(patcher.stop)

    def push(self):
        hook.push_gist(STATE, data.load_config())
        data._file_cache.update(config_mtime=None, config=None)

    def test_first_push_creates_device_and_registry_gists(self):
        self.write(self.config, {"github_pat": "t", "multi_user": True})
        self.push()
        self.assertEqual(len(self.github.gists), 2)
        config = self.read(self.config)
        device = config["gists"][hook.HOSTNAME]
        registry = self.github.gists[config["registry_gist_id"]]
        self.assertEqual(json.loads(registry[hook.REGISTRY_FILENAME]["content"])
                         ["devices"][hook.HOSTNAME]["gist_id"], device)
        self.push()  # later pushes update the same two gists
        self.assertEqual(len(self.github.gists), 2)

    def test_second_device_joins_the_existing_registry(self):
        self.write(self.config, {"github_pat": "t", "multi_user": True})
        self.push()
        self.write(self.config, {"github_pat": "t", "multi_user": True})
        with mock.patch.object(hook, "HOSTNAME", "other-pc"):
            data._file_cache.update(config_mtime=None, config=None)
            self.push()
        self.assertEqual(len(self.github.gists), 3)

    def test_failed_search_does_not_create_a_second_registry(self):
        self.write(self.config, {"github_pat": "t", "multi_user": True})
        real = self.github.__call__

        def search_fails(request, *args, **kwargs):
            if "per_page" in request.full_url:
                raise OSError("timeout")
            return real(request, *args, **kwargs)

        with mock.patch("urllib.request.urlopen", search_fails):
            self.push()
        self.assertEqual(len(self.github.gists), 1)  # this device's gist only

    def test_nothing_is_sent_when_sync_is_off(self):
        self.write(self.config, {"github_pat": "t", "multi_user": False})
        self.push()
        self.assertEqual(self.github.gists, {})

    def test_app_reads_other_devices_under_their_labels(self):
        self.write(self.config, {"github_pat": "t", "multi_user": True,
                                 "devices": {"other-pc": "Shanku"}})
        with mock.patch.object(hook, "HOSTNAME", "other-pc"):
            self.push()
        data._file_cache.update(config_mtime=None, config=None)
        remote.fetch()
        self.assertEqual(remote.cache["device_buckets"], {"2026-01-01": {"Shanku": 7}})
        self.assertEqual(remote.cache["device_names"], {"other-pc": "Shanku"})

    def test_only_one_background_fetch_at_a_time(self):
        remote.cache["last_fetch"] = 0.0
        with mock.patch.object(remote.threading, "Thread") as thread:
            remote.refresh_if_old()
            remote.refresh_if_old()
        self.assertEqual(thread.call_count, 1)

    def test_app_survives_github_being_down(self):
        self.write(self.config, {"github_pat": "t"})
        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            remote.fetch()
        self.assertEqual(remote.cache["device_buckets"], {})


if __name__ == "__main__":
    unittest.main()

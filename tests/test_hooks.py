"""hook.py (token counting) and statusline_hook.py (official percentages)."""
import json, os, time, unittest
from datetime import datetime, timezone
from unittest import mock

from tests.support import TempCase, hook, statusline_hook


class TokenCounting(TempCase):
    def test_counts_input_cache_write_and_output_but_not_cache_reads(self):
        line = {"type": "assistant", "timestamp": "2026-01-01T00:00:00Z",
                "usage": {"input_tokens": 1, "cache_creation_input_tokens": 2,
                          "output_tokens": 4, "cache_read_input_tokens": 1000}}
        path = os.path.join(self.projects, "x.jsonl")
        with open(path, "w") as f:
            # duplicate write, a user turn and a broken line are all ignored
            f.write("\n".join([json.dumps(line), json.dumps(line),
                               json.dumps({**line, "type": "user"}), "{broken"]))
        self.assertEqual([tok for _, tok in hook.parse_file(path)], [7])

    def test_rolling_windows(self):
        self.log_usage((60, 1), (6 * 3600, 10), (2 * 86400, 100), (10 * 86400, 1000),
                       (40 * 86400, 10000))
        rows, _ = hook.scan_all({})
        self.assertEqual(hook.bucket(rows, datetime.now(timezone.utc)),
                         {"h5": 1, "h24": 11, "d7": 111, "d30": 1111})

    def test_unchanged_files_come_from_cache(self):
        self.log_usage((60, 5))
        _, cache = hook.scan_all({})
        with mock.patch.object(hook, "parse_file") as parse:
            rows, _ = hook.scan_all(cache)
        parse.assert_not_called()
        self.assertEqual(rows[0][1], 5)

    def test_stop_event_writes_state_and_skips_sync_without_token(self):
        self.log_usage((60, 500))
        self.write(self.config, {"limit_h5": 2000})
        self.run_main(hook, {"session_id": "s"})
        state = self.read(self.state)
        self.assertEqual((state["tokens_used"], state["tokens_left"]), (500, 1500))
        self.assertEqual(sum(state["daily_buckets"].values()), 500)


@unittest.skipUnless(hasattr(time, "tzset"), "can't set the time zone here")
class LocalDays(TempCase):
    def test_late_night_work_counts_on_the_local_day(self):
        with mock.patch.dict(os.environ, {"TZ": "Asia/Kolkata"}):
            time.tzset()
            self.addCleanup(time.tzset)
            two_am = datetime.fromtimestamp(time.time() - 86400).replace(hour=2, minute=0)
            self.log_usage((time.time() - two_am.timestamp(), 500))
            self.run_main(hook, {"session_id": "s"})
            buckets = self.read(self.state)["daily_buckets"]
        self.assertEqual(buckets[two_am.strftime("%Y-%m-%d")], 500)


class StatusLine(TempCase):
    def feed(self, pct, resets_at, week=None):
        limits = {"five_hour": {"used_percentage": pct, "resets_at": resets_at}}
        if week is not None:
            limits["seven_day"] = {"used_percentage": week, "resets_at": resets_at + 86400}
        self.run_main(statusline_hook, {"rate_limits": limits})

    def test_writes_official_percentage(self):
        self.feed(42.5, 9000)
        self.assertEqual(self.read(self.rate)["official_pct"], 42.5)

    def test_lower_reading_in_same_window_is_ignored(self):
        self.feed(50, 9000)
        self.feed(20, 9000)
        self.assertEqual(self.read(self.rate)["official_pct"], 50)
        self.feed(5, 27000)  # new window
        self.assertEqual(self.read(self.rate)["official_pct"], 5)

    def test_missing_rate_data_keeps_the_last_reading(self):
        self.feed(50, 9000)
        self.run_main(statusline_hook, {})
        self.assertEqual(self.read(self.rate)["official_pct"], 50)

    def test_limits_are_calculated_from_weekly_percentage(self):
        self.write(self.state, {"windows": {"d7": 700}})
        self.feed(10, int(time.time()), week=10)
        config = self.read(self.config)
        self.assertEqual((config["limit_d7"], config["limit_h24"], config["limit_d30"]),
                         (7000, 1000, 30000))
        self.assertNotIn("limit_h5", config)

    def test_multi_device_leaves_limits_to_the_app(self):
        self.write(self.config, {"multi_user": True})
        self.write(self.state, {"windows": {"d7": 700}})
        self.feed(10, 9000, week=10)
        self.assertNotIn("limit_d7", self.read(self.config))


if __name__ == "__main__":
    unittest.main()

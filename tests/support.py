"""Shared test setup: every test runs in a temp folder, with GitHub cut off."""
import io, json, os, shutil, sys, tempfile, time, unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import admin_core, admin_web, app, hook, install_limits, limit_hook, statusline_hook


def offline(*_, **__):
    raise OSError("tests must not use the network")


class TempCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        p = lambda name: os.path.join(self.dir, name)
        self.config, self.rate = p("config.json"), p("rate_state.json")
        self.state = p(f"state_{hook.HOSTNAME}.json")
        self.projects = p("projects")
        os.makedirs(self.projects)
        patches = {
            hook: dict(BASE_DIR=self.dir, CONFIG_FILE=self.config, DEBUG_FILE=p("debug.log"),
                       STATE_FILE=self.state, PROJECTS_DIR=self.projects, _urlopen=offline),
            statusline_hook: dict(BASE_DIR=self.dir, RATE_FILE=self.rate, STATE_FILE=self.state),
            app: dict(BASE_DIR=self.dir, CONFIG_FILE=self.config, RATE_FILE=self.rate,
                      STATE_FILE=self.state, _LOCAL_STATE_FILE=self.state,
                      ICON_SLOT=[p("a.png"), p("b.png")], _gist_urlopen=offline),
            admin_core: dict(BASE_DIR=self.dir, CONFIG_FILE=self.config, RATE_FILE=self.rate,
                             CACHE_FILE=p("limits_cache.json")),
            install_limits: dict(BASE=self.dir, CONFIG=self.config, SETTINGS=p("settings.json")),
        }
        for module, values in patches.items():
            patcher = mock.patch.multiple(module, **values)
            patcher.start()
            self.addCleanup(patcher.stop)
        app._file_cache.update(config_mtime=None, config=None, state_mtime=None,
                               rate_mtime=None, state=None)
        app._remote_cache.update(last_fetch=time.time(), device_buckets={}, device_names={})
        admin_web._sessions.clear()

    def write(self, path, data):
        with open(path, "w") as f:
            json.dump(data, f)

    def read(self, path):
        with open(path) as f:
            return json.load(f)

    def log_usage(self, *entries, name="a.jsonl"):
        """entries: (seconds_ago, input_tokens)."""
        with open(os.path.join(self.projects, name), "w") as f:
            for ago, tokens in entries:
                ts = datetime.fromtimestamp(time.time() - ago, timezone.utc).isoformat()
                f.write(json.dumps({"type": "assistant", "timestamp": ts,
                                    "message": {"usage": {"input_tokens": tokens}}}) + "\n")

    def run_main(self, module, event):
        """Run a hook's main() with `event` on stdin. Returns (result, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(event))), \
                redirect_stdout(out), redirect_stderr(err):
            result = module.main()
        return result, out.getvalue(), err.getvalue()


class FakeGist:
    """In-memory stand-in for admin_core.api."""
    def __init__(self):
        self.files = {}

    def __call__(self, url, body=None, method="GET", timeout=6):
        if method in ("POST", "PATCH"):
            self.files.update(body["files"])
            return {"id": "g1"}
        if "per_page" in url:
            return [{"id": "g1", "files": self.files}] if self.files else []
        return {"files": self.files}

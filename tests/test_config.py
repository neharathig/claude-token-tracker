"""config_store: several writers must not undo each other."""
import os, subprocess, sys, unittest

from tests.support import ROOT, TempCase, data, hook
import config_store

WRITER = """
import sys; sys.path.insert(0, sys.argv[1])
import config_store
for i in range(40):
    config_store.update(sys.argv[2], lambda c: c.update({sys.argv[3] + str(i): i}))
"""


class Writers(TempCase):
    def test_simultaneous_processes_lose_nothing(self):
        writers = [subprocess.Popen([sys.executable, "-c", WRITER, ROOT, self.config, name])
                   for name in "abcd"]
        self.assertEqual([w.wait(timeout=60) for w in writers], [0] * 4)
        self.assertEqual(len(self.read(self.config)), 160)

    def test_each_writer_keeps_the_others_settings(self):
        data.save_config({"warn_at": 40})
        hook._save_config_updates({"gists": {"mac": "1"}})
        hook._save_config_updates({"gists": {"win": "2"}})
        data.save_config({"stop_at": 70})
        self.assertEqual(self.read(self.config),
                         {"warn_at": 40, "stop_at": 70, "gists": {"mac": "1", "win": "2"}})

    def test_leaves_no_temp_files(self):
        config_store.update(self.config, lambda c: c.update(a=1))
        self.assertFalse([n for n in os.listdir(self.dir) if n.endswith(".tmp")])


if __name__ == "__main__":
    unittest.main()

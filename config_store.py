"""
The one way to change config.json. The dashboard, menu bar and both hooks all write
it, so each takes a lock, re-reads the file, changes it and replaces it atomically.
"""
import json, os, tempfile
from contextlib import contextmanager


@contextmanager
def _locked(path):
    with open(path + ".lock", "a+") as f:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)  # gives up after about 10s
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)  # released when the file closes
            yield


def update(path, change):
    """Apply change(dict) to the latest contents of `path` and save. Returns the result."""
    with _locked(path):
        try:
            with open(path, encoding="utf-8-sig") as f:
                config = json.load(f)
        except (OSError, ValueError):
            config = {}
        change(config)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(config, f, indent=2)
            os.replace(tmp, path)
        except Exception:
            os.unlink(tmp)
            raise
        return config

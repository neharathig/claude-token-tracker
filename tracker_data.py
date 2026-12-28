"""Where the dashboard and menu bar get their data: config.json and the state files."""
import json
import os
import socket

import config_store
import hook

BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
PORT        = 8765

LOCAL_HOSTNAME   = socket.gethostname()
_LOCAL_STATE_FILE = os.path.join(BASE_DIR, f"state_{LOCAL_HOSTNAME}.json")
# Legacy fallback: if device-specific file doesn't exist yet, fall back to state.json
# hook.py migrates it on its first run; app.py reads whichever exists
def local_state_path():
    if os.path.exists(_LOCAL_STATE_FILE):
        return _LOCAL_STATE_FILE
    legacy = os.path.join(BASE_DIR, "state.json")
    if os.path.exists(legacy):
        return legacy
    return _LOCAL_STATE_FILE

DEFAULT_CONFIG = {
    "warn_at":    50,
    "stop_at":    60,
    "limit_h5":   3_454_000,
    "limit_h24":  494_000,
    "limit_d7":   3_454_000,
    "limit_d30":  14_803_000,
    "multi_user": False,
}

def log(message):
    """Record a problem in hook_debug.log. Logging must never stop the app."""
    try:
        hook.log(f"app: {message}")
    except OSError:
        pass

_file_cache = {"config_mtime": None, "config": None,
               "state_mtime":  None, "rate_mtime": None, "state": None}

def load_config():
    try:
        mtime = os.path.getmtime(CONFIG_FILE)
        if mtime == _file_cache["config_mtime"] and _file_cache["config"] is not None:
            return _file_cache["config"]
        with open(CONFIG_FILE) as f:
            result = {**DEFAULT_CONFIG, **json.load(f)}
        _file_cache["config_mtime"] = mtime
        _file_cache["config"] = result
        return result
    except FileNotFoundError:
        return DEFAULT_CONFIG.copy()
    except Exception as e:
        log(f"config.json unreadable, using defaults: {e}")
        return DEFAULT_CONFIG.copy()

def save_config(updates):
    """Merge `updates` into config.json; keys not given are left as they are."""
    try:
        config_store.update(CONFIG_FILE, lambda cfg: cfg.update(updates))
        _file_cache["config_mtime"] = None  # force reload on next tick
    except Exception as e:
        log(f"settings not saved: {e}")

RATE_FILE = os.path.join(BASE_DIR, "rate_state.json")

def load_state():
    path = local_state_path()
    try:
        s_mtime = os.path.getmtime(path)
    except Exception:
        s_mtime = None
    try:
        r_mtime = os.path.getmtime(RATE_FILE)
    except Exception:
        r_mtime = None

    if (s_mtime is not None and s_mtime == _file_cache["state_mtime"] and
            r_mtime is not None and r_mtime == _file_cache["rate_mtime"] and
            _file_cache["state"] is not None):
        return _file_cache["state"]

    try:
        with open(path) as f:
            state = json.load(f)
    except Exception:
        state = {"tokens_used": 0, "tokens_left": None, "last_updated": None}
    try:
        with open(RATE_FILE) as f:
            state.update(json.load(f))   # merge rate data on top — no race, separate files
    except FileNotFoundError:
        pass
    except Exception as e:
        log(f"rate_state.json unreadable: {e}")

    _file_cache["state_mtime"] = s_mtime
    _file_cache["rate_mtime"]  = r_mtime
    _file_cache["state"]       = state
    return state

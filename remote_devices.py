"""Usage from the other devices on this account, read through their gists."""
import json
import threading
import time

import tracker_data as data
from gist_client import GistClient

REMOTE_REFRESH    = 5 * 60    # seconds between fetches
REGISTRY_FILENAME = "claude_tracker_registry.json"

cache = {
    "last_fetch":     0.0,
    "device_buckets": {},  # {"2024-01-01": {"Work Mac": 12000, "Windows": 3000}, ...}
    "device_names":   {},  # {hostname: label}
}
lock = threading.Lock()

def _search_registry_gist(client):
    """Search the user's gists for the shared registry file. Returns gist_id or ''."""
    try:
        return client.find(REGISTRY_FILENAME)
    except Exception as e:
        data.log(f"registry search failed: {e}")
        return ""

def _read_registry(registry_gist_id, client):
    """Read the registry Gist. Returns {hostname: gist_id} map."""
    try:
        files    = client.files(registry_gist_id)
        registry = json.loads(files.get(REGISTRY_FILENAME, {}).get("content", "{}"))
        return {hostname: entry.get("gist_id", "")
                for hostname, entry in registry.get("devices", {}).items()}
    except Exception as e:
        data.log(f"registry read failed: {e}")
        return {}

def fetch():
    """Discover all devices via Registry Gist, fetch their state, update cache."""
    config = data.load_config()
    pat    = config.get("github_pat", "").strip()
    labels = config.get("devices", {})

    if not pat:
        with lock:
            cache["last_fetch"] = time.time()
        return

    client = GistClient(pat)

    # Find registry Gist (use cached ID, else search)
    registry_gist_id = config.get("registry_gist_id", "")
    if not registry_gist_id:
        registry_gist_id = _search_registry_gist(client)

    if not registry_gist_id:
        with lock:
            cache["last_fetch"] = time.time()
        return

    # Read device→gist_id map from registry
    device_gist_map = _read_registry(registry_gist_id, client)

    merged = {}
    names  = {}

    for hostname, gist_id in device_gist_map.items():
        if hostname == data.LOCAL_HOSTNAME or not gist_id:
            continue
        label    = labels.get(hostname, hostname)
        filename = f"state_{hostname}.json"
        try:
            content = client.files(gist_id).get(filename, {}).get("content", "")
            if content:
                daily = json.loads(content).get("daily_buckets", {})
                for day, tok in daily.items():
                    if isinstance(tok, (int, float)) and tok > 0:
                        merged.setdefault(day, {})[label] = int(tok)
                names[hostname] = label
        except Exception as e:
            data.log(f"could not fetch usage for {label}: {e}")

    with lock:
        cache["last_fetch"]     = time.time()
        cache["device_buckets"] = merged
        cache["device_names"]   = names

def refresh_if_old():
    """Trigger a background refresh if >5 minutes have elapsed since last fetch."""
    with lock:
        if time.time() - cache["last_fetch"] <= REMOTE_REFRESH:
            return
        cache["last_fetch"] = time.time()  # claimed: later callers don't start another
        threading.Thread(target=fetch, daemon=True).start()

def device_buckets_for(local_state, config):
    """Merge local device daily_buckets with remote cached data."""
    local_label = config.get("devices", {}).get(data.LOCAL_HOSTNAME, data.LOCAL_HOSTNAME)
    local_daily = local_state.get("daily_buckets", {})

    device_buckets = {}
    for day, tok in local_daily.items():
        if isinstance(tok, (int, float)) and tok > 0:
            device_buckets.setdefault(day, {})[local_label] = int(tok)

    if not config.get("multi_user", False):
        return device_buckets

    refresh_if_old()
    with lock:
        remote_db = dict(cache["device_buckets"])

    for day, dev_dict in remote_db.items():
        for dev_label, tok in dev_dict.items():
            if dev_label != local_label:
                device_buckets.setdefault(day, {})[dev_label] = tok

    return device_buckets

def device_names_for(config):
    local_label = config.get("devices", {}).get(data.LOCAL_HOSTNAME, data.LOCAL_HOSTNAME)
    names = {data.LOCAL_HOSTNAME: local_label}
    with lock:
        names.update(cache["device_names"])
    return names


def forget():
    """Fetch again on the next request, e.g. after the token or a label changed."""
    with lock:
        cache["last_fetch"] = 0.0

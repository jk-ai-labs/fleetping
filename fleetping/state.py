"""Persistence of the host list under ~/.config/fleetping/state.json.

Format: {"hosts": {"<host>": {"state": "active"|"removed", "ts": <float>}}}
The old format (a plain list of hosts) is migrated on load (ts=0), so that
fresh mesh info wins on the first sync.
"""

import json
import logging
import os
import tempfile

log = logging.getLogger(__name__)

# Respect the XDG configuration directory (default ~/.config) so that
# tests/instances can isolate their state (XDG_CONFIG_HOME=...).
STATE_PATH = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
    "fleetping", "state.json"
)


def load_hosts_dict():
    """Host list as a dict host -> {"state", "ts"}; empty if the file is missing."""
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    hosts = data.get("hosts")
    if isinstance(hosts, list):  # migrate old format
        return {h: {"state": "active", "ts": 0.0}
                for h in hosts if isinstance(h, str) and h}
    if isinstance(hosts, dict):
        result = {}
        for host, meta in hosts.items():
            if not isinstance(meta, dict) or "ts" not in meta:
                continue
            try:
                ts = float(meta["ts"])
            except (TypeError, ValueError):
                # Discard corrupted/tampered entries instead of crashing on
                # startup (otherwise state.json would have to be repaired by
                # hand)
                log.warning("state: entry %r has invalid ts – ignoring",
                            host)
                continue
            result[host] = {"state": meta.get("state", "active"), "ts": ts}
        return result
    return {}


def load_hosts():
    """Only the active hosts (compatibility helper)."""
    return [h for h, m in load_hosts_dict().items() if m["state"] == "active"]


def load_order():
    """Persisted host order (list of names, possibly empty)."""
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    order = data.get("order")
    if isinstance(order, list):
        return [h for h in order if isinstance(h, str) and h]
    return []


def load_mutes():
    """Mute state as stored: either the shared map {instance: {host: ts}}
    or (old format) a plain list of hosts muted on this instance.

    Sanitization/migration happens in mesh.Mesh (it knows the instance
    name); this only returns the raw structure.
    """
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    mutes = data.get("muted")
    if isinstance(mutes, list):
        return [h for h in mutes if isinstance(h, str) and h]
    if isinstance(mutes, dict):
        return mutes
    return {}


def save_hosts(hosts_dict, order=None, mutes=None):
    """Write the host list atomically (temp file first, then replace).

    ``order``: optional host ordering (persisted per instance, drag & drop
    in the GUI); if omitted, the current order is kept.
    ``mutes``: optional shared mute map {instance: {host: ts}}; if
    omitted, the current mute state is kept.
    """
    directory = os.path.dirname(STATE_PATH)
    os.makedirs(directory, exist_ok=True)
    log.debug("state: saving %d entries", len(hosts_dict))
    payload = {"hosts": hosts_dict}
    if order is not None:
        payload["order"] = list(order)
    if mutes is not None:
        payload["muted"] = mutes
    fd, tmp = tempfile.mkstemp(dir=directory, prefix="state.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.write("\n")
        os.replace(tmp, STATE_PATH)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

"""Authentication: web basic auth, peer HMAC and secret persistence.

Three building blocks:

1. **Web GUI (Basic Auth)**: admin user/password for all web routes.
   Password sources in priority order: env ``FLEETPING_ADMIN_PASS`` →
   ``--admin-pass-file`` → otherwise generated on first start and persisted
   in ``admin.json`` (0600) so that restarts keep the password.
   TLS is terminated later by a Traefik proxy; basic auth is neutral for
   that setup.

2. **Peer auth (HMAC-SHA256)**: every mesh sync carries the headers
   ``X-Fleetping-Id``, ``X-Fleetping-Ts`` and ``X-Fleetping-Sig``; the sig is
   ``HMAC(key, "<name>:<ts>:<sha256(body)>")``. The key is either the peer's
   secret (authorized) or the trust anchor (join/request mode).
   See ``TS_WINDOW`` for the replay window.

3. **Persistence (0600)**: ``instance.json`` (own instance secret),
   ``trust.json`` (secrets/status of peers), ``admin.json`` (only for a
   generated web password).
"""

import hashlib
import hmac
import json
import logging
import os
import secrets
import tempfile
import time

log = logging.getLogger(__name__)

TS_WINDOW = 120  # seconds: tolerance for clock/runtime drift
REALM = "fleetping"


# -- Basic auth (web GUI) -------------------------------------------------------

def check_basic(headers, user, password):
    """Check the Authorization header against the admin credentials (constant-time)."""
    header = headers.get("Authorization") or ""
    if not header.startswith("Basic "):
        return False
    try:
        import base64
        raw = base64.b64decode(header[6:]).decode("utf-8")
        got_user, _, got_pass = raw.partition(":")
    except (ValueError, UnicodeDecodeError):
        return False
    return (hmac.compare_digest(got_user, user)
            and hmac.compare_digest(got_pass, password))


def challenge_header():
    return f'Basic realm="{REALM}", charset="UTF-8"'


def resolve_admin(user_arg, pass_file=None, store_dir=None):
    """(user, password) for the web GUI; generates and persists as needed.

    Order of password sources: env ``FLEETPING_ADMIN_PASS``, ``pass_file``,
    otherwise ``admin.json`` in the store (generate, 0600).
    """
    user = (user_arg or "admin").strip() or "admin"
    password = os.environ.get("FLEETPING_ADMIN_PASS")
    if password:
        return user, password, "env"
    if pass_file:
        try:
            with open(os.path.expanduser(pass_file), encoding="utf-8") as f:
                password = f.read().strip()
            if password:
                return user, password, pass_file
        except OSError as exc:
            log.warning("admin: password file %s not readable (%s)",
                        pass_file, exc)
    store = os.path.join(store_dir or config_dir(), "admin.json")
    try:
        with open(store, encoding="utf-8") as f:
            data = json.load(f)
        if data.get("user") == user and data.get("password"):
            return user, data["password"], store
    except (OSError, ValueError):
        pass
    password = secrets.token_urlsafe(18)
    _write_private(store, {"user": user, "password": password})
    log.warning("admin: web password was generated and stored under %s "
                "(chmod 600) – view the value there; env FLEETPING_ADMIN_PASS "
                "overrides it", store)
    return user, password, store


# -- Peer HMAC ------------------------------------------------------------------

def sign(name, key, body):
    """Header values for an authenticated sync request/response."""
    ts = str(int(time.time()))
    digest = hashlib.sha256(body or b"").hexdigest()
    sig = hmac.new(key.encode("utf-8"),
                   f"{name}:{ts}:{digest}".encode("utf-8"),
                   hashlib.sha256).hexdigest()
    return {"X-Fleetping-Id": name, "X-Fleetping-Ts": ts, "X-Fleetping-Sig": sig}


def verify_sig(headers, key, body):
    """Verify sig + time window; True only for a valid signature."""
    pid = headers.get("X-Fleetping-Id")
    ts = headers.get("X-Fleetping-Ts")
    sig = headers.get("X-Fleetping-Sig")
    if not pid or not ts or not sig:
        return False, None
    try:
        age = abs(time.time() - float(ts))
    except ValueError:
        return False, pid
    if age > TS_WINDOW:
        return False, pid
    digest = hashlib.sha256(body or b"").hexdigest()
    expect = hmac.new(key.encode("utf-8"),
                      f"{pid}:{ts}:{digest}".encode("utf-8"),
                      hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expect, sig):
        return False, pid
    return True, pid


# -- Persistence ----------------------------------------------------------------

def config_dir():
    return os.path.join(
        os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
        "fleetping",
    )


def write_private(path, obj):
    """Write JSON atomically and symlink-safe (0600).

    The temporary filename comes from ``mkstemp`` (not predictable) and is
    placed in the target directory, so an attacker-crafted symlink pointing
    to a fixed name ``<file>.tmp`` cannot be overwritten.
    """
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory,
                               prefix=os.path.basename(path) + "-",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=2)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


_write_private = write_private  # internal legacy name


def load_instance_secret(store_dir=None):
    """Load the own instance secret or create it on first start."""
    path = os.path.join(store_dir or config_dir(), "instance.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data.get("secret"), str) and data["secret"]:
            return data["secret"]
    except (OSError, ValueError):
        pass
    secret = secrets.token_urlsafe(24)
    _write_private(path, {"secret": secret,
                          "created": time.time()})
    log.info("auth: own instance secret created (%s)", path)
    return secret


def load_trust(store_dir=None):
    """Load the trust table {pid: {"secret", "status", "ts"}} (0600 file)."""
    path = os.path.join(store_dir or config_dir(), "trust.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {pid: dict(v) for pid, v in data.items()
                    if isinstance(v, dict)}
    except (OSError, ValueError):
        pass
    return {}


def save_trust(trust, store_dir=None):
    path = os.path.join(store_dir or config_dir(), "trust.json")
    _write_private(path, trust)

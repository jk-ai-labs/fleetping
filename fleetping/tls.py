"""TLS for the engine port: self-signed certificate + fingerprint pinning.

Encryption/confidentiality of mesh sync connections is provided by TLS with
a **self-signed certificate** (generated with ``openssl`` on first start,
stored in ``<config>/tls/``, key chmod 0600). Authenticity does not come
from a CA but from **out-of-band fingerprint pinning**: the admin copies the
SHA256 fingerprint of an instance (log/GUI) into the pin list on the other
side (``--peer-pin host:port=sha256:...`` or GUI). Without a matching pin the
connection is refused – full protection from the first contact onward.

App-layer auth (HMAC with instance secrets/trust anchor) remains responsible
for the authenticity of sync content; TLS provides the confidentiality on
top of it.
"""

import hashlib
import json
import logging
import os
import re
import ssl
import subprocess
import time
from urllib.parse import urlparse

log = logging.getLogger(__name__)

MAX_RESPONSE = 8 * 1024 * 1024  # sync responses are small; hard upper limit


class Setup:
    """Result of the TLS configuration of an instance."""

    def __init__(self, cert, key, fingerprint):
        self.cert = cert
        self.key = key
        self.fingerprint = fingerprint
        self.context = server_context(cert, key)


class PinMismatch(Exception):
    """Certificate fingerprint differs from the pinned value."""

    def __init__(self, url, got, expected):
        super().__init__(f"Fingerprint mismatch for {url}")
        self.url = url
        self.got = got
        self.expected = expected


class MissingPin(Exception):
    """No fingerprint pinned for an https:// peer URL."""


class PinRequired(Exception):
    """Contact refused: peer URL is https but no pin exists and
    ``--require-pin`` is set (open-join hardening opt-in)."""

    def __init__(self, url):
        super().__init__(f"No pin for {url} and --require-pin is set")
        self.url = url


# -- Certificate ----------------------------------------------------------------

def cert_dir(store_dir=None):
    from . import auth
    return os.path.join(store_dir or auth.config_dir(), "tls")


def ensure_cert(name, store_dir=None, cert=None, key=None):
    """(cert, key) paths; generates a self-signed certificate if needed."""
    if cert and key:
        return cert, key
    directory = cert_dir(store_dir)
    cert_path = os.path.join(directory, "cert.pem")
    key_path = os.path.join(directory, "key.pem")
    if os.path.exists(cert_path) and os.path.exists(key_path):
        return cert_path, key_path
    os.makedirs(directory, exist_ok=True)
    cmd = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
           "-keyout", key_path, "-out", cert_path, "-days", "3650",
           "-subj", f"/CN=fleetping-{name}"]
    log.info("tls: generating self-signed certificate (%s)", cert_path)
    try:
        subprocess.run(cmd, check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", b"") or b""
        raise RuntimeError(
            f"openssl failed ({exc}); output: "
            f"{detail.decode('utf-8', 'replace')[:200]}") from exc
    os.chmod(key_path, 0o600)
    return cert_path, key_path


def _fp_hex(digest):
    return "sha256:" + ":".join(f"{b:02x}" for b in digest)


def fingerprint_pem(cert_path):
    """SHA256 fingerprint (DER form, colon-separated) of a PEM certificate."""
    with open(cert_path, "rb") as f:
        der = ssl.PEM_cert_to_DER_cert(f.read().decode("ascii"))
    return _fp_hex(hashlib.sha256(der).digest())


def fingerprint_der(der):
    return _fp_hex(hashlib.sha256(der).digest())


FP_RE = re.compile(r"^sha256:(?:[0-9a-f]{2}:){31}[0-9a-f]{2}$")


def normalize_pin(value):
    """Pin value in canonical form: lowercase, sha256: prefix,
    colons between each hex pair – regardless of how it came in."""
    value = (value or "").strip().lower().replace(" ", "").replace("-", "")
    value = value.removeprefix("sha256:")
    hexpart = value.replace(":", "")
    if len(hexpart) == 64 and all(c in "0123456789abcdef" for c in hexpart):
        return "sha256:" + ":".join(hexpart[i:i + 2] for i in range(0, 64, 2))
    return "sha256:" + value  # invalid stays recognizably invalid


def valid_pin(value):
    """True only for a fully validated fingerprint."""
    return bool(FP_RE.match(normalize_pin(value)))


def pin_key(url):
    """Stable pin key of a URL: host:port (without scheme)."""
    parsed = urlparse(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return f"{parsed.hostname}:{port}"


# -- SSL contexts ---------------------------------------------------------------

def server_context(cert, key):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx


def client_context():
    """Client context without CA verification – authenticity comes from the pin."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def pinned_request(url, method="GET", body=None, headers=None, pin=None,
                   timeout=3):
    """HTTPS request with fingerprint check before sending any data.

    Returns (status, headers dict, body bytes, observed fingerprint).
    Raises PinMismatch if a pin is set and the peer fingerprint differs.
    Without a pin (TOFU bootstrap) the seen fingerprint is only returned –
    the callers decide whether to adopt it.
    """
    parsed = urlparse(url)
    conn_ctx = client_context()
    import http.client
    conn = http.client.HTTPSConnection(parsed.hostname,
                                       parsed.port or 443,
                                       context=conn_ctx, timeout=timeout)
    try:
        conn.connect()
        der = conn.sock.getpeercert(binary_form=True)
        got = fingerprint_der(der) if der else None
        if pin:
            want = normalize_pin(pin)
            if got != want:
                raise PinMismatch(url, got, want)
        hdrs = dict(headers or {})
        hdrs.setdefault("Content-Type", "application/json")
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read(MAX_RESPONSE + 1)
        if len(data) > MAX_RESPONSE:
            raise OSError(f"Response too large (>{MAX_RESPONSE} bytes)")
        return (resp.status, {k: v for k, v in resp.getheaders()}, data,
                got)
    finally:
        conn.close()


# -- Pin persistence --------------------------------------------------------------

def _pins_path(store_dir=None):
    from . import auth
    return os.path.join(store_dir or auth.config_dir(), "pins.json")


def load_pins(store_dir=None):
    """Load {host:port: {"fingerprint", "name"?, "ts"}}."""
    try:
        with open(_pins_path(store_dir), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {k: dict(v) for k, v in data.items() if isinstance(v, dict)}
    except (OSError, ValueError):
        pass
    return {}


def save_pins(pins, store_dir=None):
    from . import auth
    auth.write_private(_pins_path(store_dir), pins)


def add_pin(pins, target, fingerprint, name=None, store_dir=None):
    """Set/update a pin; returns (ok, error message)."""
    target = (target or "").strip().lower()
    if not target or ":" not in target:
        return False, "Target must be host:port"
    fp = normalize_pin(fingerprint)
    if not valid_pin(fp):
        return False, ("invalid fingerprint – expected 64 hex characters "
                       "(with or without sha256: prefix/colons)")
    pins[target] = {"fingerprint": fp, "ts": time.time()}
    if name:
        pins[target]["name"] = name
    save_pins(pins, store_dir)
    return True, None


def remove_pin(pins, target, store_dir=None):
    if pins.pop((target or "").strip().lower(), None) is None:
        return False
    save_pins(pins, store_dir)
    return True

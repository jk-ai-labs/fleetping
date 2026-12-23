"""Web part: serves the GUI and proxies /api/* to the engine API.

GUI access protection: **login page** (`/login`) with a session cookie
(`fleetping_session`, HttpOnly, SameSite=Lax, Secure behind a TLS proxy via
X-Forwarded-Proto); no more Basic-Auth prompt in the browser. The admin
credentials come unchanged from auth.resolve_admin (env/file/generated).
TLS will later be terminated by a Traefik proxy in front.
"""

import hmac
import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import tls
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

log = logging.getLogger(__name__)

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}

SESSION_COOKIE = "fleetping_session"
SESSION_TTL = 12 * 3600  # Seconds, sliding per session


class WebHandler(BaseHTTPRequestHandler):
    """Static files + API proxy to the engine (login page + session)."""

    def log_message(self, fmt, *args):
        # Deliberately without headers: never log cookies/passwords.
        # On a malformed request line (e.g. a TLS handshake against this
        # plaintext port) command/path do not exist yet – guard with
        # getattr so logging cannot crash the error path itself.
        log.debug("web: %s %s", getattr(self, "command", "?"),
                  getattr(self, "path", "?"))

    # -- Session ------------------------------------------------------------

    def _session_token(self):
        header = self.headers.get("Cookie") or ""
        for part in header.split(";"):
            name, _, value = part.strip().partition("=")
            if name == SESSION_COOKIE and value:
                return value
        return None

    def _session_valid(self):
        token = self._session_token()
        if not token:
            return False
        server = self.server
        with server._sessions_lock:
            expiry = server.sessions.get(token)
            if expiry is None or expiry < time.time():
                server.sessions.pop(token, None)
                return False
            # sliding extension
            server.sessions[token] = time.time() + SESSION_TTL
            return True

    def _cookie_header(self, token=None, max_age=None):
        parts = [f"{SESSION_COOKIE}={token or ''}", "Path=/", "HttpOnly",
                 "SameSite=Lax"]
        if self.headers.get("X-Forwarded-Proto") == "https":
            parts.append("Secure")  # behind TLS proxy (Traefik)
        if max_age is not None:
            parts.append(f"Max-Age={max_age}")
        return "; ".join(parts)

    def _login_page(self, error=False):
        path = os.path.join(STATIC_DIR, "login.html")
        with open(path, "rb") as f:
            data = f.read()
        if error:
            data = data.replace(b"<!--ERROR-->",
                                "<p class='error'>Access denied – "
                                "wrong username or password.</p>"
                                .encode("utf-8"))
        else:
            data = data.replace(b"<!--ERROR-->", b"")
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPES[".html"])
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # -- Access check -------------------------------------------------------

    def _authorized(self):
        """True if open or session valid; otherwise a response was sent."""
        if not getattr(self.server, "admin_auth", None):
            return True
        if self._session_valid():
            return True
        if urlparse(self.path).path.startswith("/api/"):
            self._send_json(401, {"error": "Login required",
                                  "login": "/login"})
        else:
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Content-Length", "0")
            self.end_headers()
        return False

    # -- Dispatch --------------------------------------------------------

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/login":
            if getattr(self.server, "admin_auth", None) and self._session_valid():
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._login_page(error=parse_qs(urlparse(self.path).query)
                             .get("error", [""])[0] == "1")
            return
        if path == "/logout":
            token = self._session_token()
            if token:
                with self.server._sessions_lock:
                    self.server.sessions.pop(token, None)
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Set-Cookie",
                             self._cookie_header(max_age=0))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/style.css":
            # Stylesheet of the login page: reachable without a session
            self._static()
            return
        if not self._authorized():
            return
        if self._is_api():
            self._proxy("GET")
        else:
            self._static()

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/login":
            self._handle_login()
            return
        if not self._authorized():
            return
        if self._is_api():
            self._proxy("POST")
        else:
            self.send_error(405)

    def do_DELETE(self):
        if not self._authorized():
            return
        if self._is_api():
            self._proxy("DELETE")
        else:
            self.send_error(405)

    def _handle_login(self):
        if not getattr(self.server, "admin_auth", None):
            self.send_response(302)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        try:
            raw = self._read_limited_body(64 * 1024).decode("utf-8",
                                                            "replace")
        except ValueError:
            # invalid/oversized input: treat like a failed attempt
            self.send_response(302)
            self.send_header("Location", "/login?error=1")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        form = {k: v[0] for k, v in parse_qs(raw).items()}
        user, password = self.server.admin_auth
        ok = (form.get("user") == user
              and hmac.compare_digest(form.get("password") or "", password))
        if not ok:
            # no redirect loop: serve the error page directly
            self.send_response(302)
            self.send_header("Location", "/login?error=1")
            self.send_header("Content-Length", "0")
            self.end_headers()
            log.warning("web: failed login for user %r",
                        form.get("user"))
            return
        token = secrets.token_urlsafe(32)
        with self.server._sessions_lock:
            now = time.time()
            self.server.sessions = {t: e for t, e in self.server.sessions.items()
                                    if e > now}  # discard expired ones
            self.server.sessions[token] = now + SESSION_TTL
        self.send_response(302)
        self.send_header("Location", "/")
        self.send_header("Set-Cookie", self._cookie_header(token))
        self.send_header("Content-Length", "0")
        self.end_headers()
        log.info("web: login successful (user %s)", user)

    def _is_api(self):
        return urlparse(self.path).path.startswith("/api/")

    # -- API proxy --------------------------------------------------------

    def _read_limited_body(self, limit):
        """Read the body; ValueError on invalid or too large length."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("invalid Content-Length")
        if length < 0:
            raise ValueError("negative Content-Length")
        if length > limit:
            raise ValueError(f"Body too large (limit {limit})")
        return self.rfile.read(length) if length else b""

    def _proxy(self, method):
        path = urlparse(self.path).path
        target = self.server.engine_url.rstrip("/") + path[len("/api"):]
        try:
            body = self._read_limited_body(1024 * 1024) or None
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        if target.startswith("https://"):
            self._proxy_https(target, method, body)
            return
        request = urllib.request.Request(target, data=body, method=method)
        request.add_header("Content-Type", "application/json")
        self._add_engine_auth(request)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                self._relay(response.status, response.headers, response.read())
        except urllib.error.HTTPError as exc:
            self._relay(exc.code, exc.headers, exc.read())
        except (urllib.error.URLError, OSError):
            self._send_json(502, {"error": "Engine unreachable"})

    def _proxy_https(self, target, method, body):
        """Proxy to an https:// engine with fingerprint pinning.

        Loopback engines (combined mode, own certificate) work without a
        pin; remote engine URLs need a pin from pins.json – otherwise the
        proxy would be a MITM vector (fake status, tampered write actions).
        """
        parsed = urlparse(target)
        host = parsed.hostname or ""
        loopback = host in ("127.0.0.1", "::1", "localhost")
        pin = None
        if not loopback:
            pin = (tls.load_pins().get(tls.pin_key(target))
                   or {}).get("fingerprint")
            if not pin:
                now = time.time()
                if now - getattr(self.server, "_nopin_warned", 0) > 60:
                    self.server._nopin_warned = now
                    log.warning("web: https:// engine without pin – "
                                "set --peer-pin %s:sha256:... (engine "
                                "fingerprint from its log/GUI)",
                                tls.pin_key(target))
                self._send_json(502, {"error": "No TLS pin set for the "
                                f"engine URL (--peer-pin "
                                f"{tls.pin_key(target)}=sha256:...)"})
                return
        if pin:
            hdrs = {}
            value = self._engine_basic_header()
            if value:
                hdrs["Authorization"] = value
            try:
                status, headers, data, _fp = tls.pinned_request(
                    target, method=method, body=body, headers=hdrs,
                    pin=pin, timeout=5)
            except tls.PinMismatch as exc:
                log.error("web: engine certificate does not match pin – "
                          "expected %s", exc.expected)
                self._send_json(502, {"error": "Engine certificate does not "
                                "match the pinned fingerprint"})
                return
            except (OSError, ValueError):
                self._send_json(502, {"error": "Engine unreachable"})
                return
            self._relay(status, headers, data)
            return
        # Loopback without pin: public client_context (no CA verification –
        # the certificate is our own from the combined mode)
        request = urllib.request.Request(target, data=body, method=method)
        request.add_header("Content-Type", "application/json")
        self._add_engine_auth(request)
        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=tls.client_context()))
        try:
            with opener.open(request, timeout=5) as response:
                self._relay(response.status, response.headers, response.read())
        except urllib.error.HTTPError as exc:
            self._relay(exc.code, exc.headers, exc.read())
        except (urllib.error.URLError, OSError):
            self._send_json(502, {"error": "Engine unreachable"})

    def _engine_basic_header(self):
        """Basic auth value for the engine from our own admin credentials."""
        creds = getattr(self.server, "admin_auth", None)
        if not creds:
            return None
        import base64
        raw = base64.b64encode(
            f"{creds[0]}:{creds[1]}".encode("utf-8")).decode("ascii")
        return f"Basic {raw}"

    def _add_engine_auth(self, request):
        """Pass our own admin credentials along to the engine.

        The engine gates (/status, /hosts, /reset, /mesh/*) require valid
        credentials for non-localhost access; the browser logs in here via
        session, which the engine knows nothing about.
        """
        value = self._engine_basic_header()
        if value:
            request.add_header("Authorization", value)

    def _relay(self, code, headers, data):
        self.send_response(code)
        self.send_header(
            "Content-Type", headers.get("Content-Type", "application/json")
        )
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # -- Static files -------------------------------------------------------

    def _static(self):
        path = urlparse(self.path).path
        if path in ("", "/"):
            path = "/index.html"
        full = os.path.normpath(os.path.join(STATIC_DIR, path.lstrip("/")))
        if os.path.dirname(full) != STATIC_DIR or not os.path.isfile(full):
            self.send_error(404, "Not found")
            return
        ext = os.path.splitext(full)[1]
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header(
            "Content-Type", CONTENT_TYPES.get(ext, "application/octet-stream")
        )
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def run_web(engine_url, port, bind="127.0.0.1", admin_auth=None):
    """Start the web server (does not block; call serve_forever or use a thread).

    ``admin_auth``: (user, password) for the login page or None = open.
    Sessions live in memory only (restart = logout).
    """
    server = ThreadingHTTPServer((bind, port), WebHandler)
    server.engine_url = engine_url
    server.admin_auth = admin_auth
    server.sessions = {}
    server._sessions_lock = threading.Lock()
    server.daemon_threads = True
    return server
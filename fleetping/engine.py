"""Ping engine: pings hosts periodically and serves a local status API."""

import json
import logging
import re
import ssl
import subprocess
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

from . import auth

log = logging.getLogger(__name__)

RTT_RE = re.compile(r"time[=<]\s*([\d.]+)\s*ms")
# A leading '-' is not allowed: otherwise e.g. "-f" would be possible as a
# host and could be interpreted by ping as an option (argument injection)
HOST_RE = re.compile(r"^(?!-)[A-Za-z0-9._:-]+$")
DEFAULT_HISTORY = 300  # Ring buffer: 300 pings ~ 5 minutes at a 1 s interval
# stderr hints that report an unsupported set of ping options
PING_USAGE_HINTS = ("illegal option", "invalid option", "unknown option", "usage:")


def validate_host(name):
    """Validate a host name (hostname or IPv4/IPv6, no spaces etc.)."""
    name = (name or "").strip()
    if not name or len(name) > 253 or not HOST_RE.match(name):
        raise ValueError(f"Invalid host: {name!r}")
    return name


def ping_once(host, timeout):
    """Ping once; return RTT in ms or None on loss/error.

    Cross-platform flags: ``-w`` (deadline in seconds) is understood by both
    Linux/iputils and macOS/BSD ping. The Linux flag ``-W`` is either invalid
    on macOS or means milliseconds – that would make every measurement on a
    Mac time out. As a safety net there is a fallback without a timeout
    flag; the subprocess timeout covers both cases.
    """
    for extra in (["-w", str(timeout)], []):
        try:
            # '--' before the host: ping stops option parsing, the host can
            # never be interpreted as an option (defense in depth – HOST_RE
            # already forbids a leading '-' anyway)
            proc = subprocess.run(
                ["ping", "-n", "-c", "1"] + extra + ["--", host],
                capture_output=True,
                text=True,
                timeout=timeout + 2,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            log.debug("ping %s: %s", host, exc)
            continue
        stderr = (proc.stderr or "").lower()
        if proc.returncode >= 2 and any(h in stderr for h in PING_USAGE_HINTS):
            log.debug("ping %s: option not supported (%r) – "
                      "falling back without timeout flag", host, (proc.stderr or "")[:120])
            continue
        match = RTT_RE.search(proc.stdout or "")
        if proc.returncode == 0 and match:
            return float(match.group(1))
        log.debug("ping %s: rc=%s stdout=%r stderr=%r", host, proc.returncode,
                  (proc.stdout or "")[:200], (proc.stderr or "")[:200])
        return None
    return None


class HostMonitor:
    """Monitors a host: pings in its own loop, counts and buffers results."""

    def __init__(self, name, timeout, history_limit=DEFAULT_HISTORY, label=None):
        self.name = name
        self.label = label or name  # Display name (for links: "src→dst")
        self.timeout = timeout
        self.history = deque(maxlen=history_limit)
        self.sent = 0
        self.lost = 0
        self.last_ok = False
        self.last_rtt = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    def start(self, interval):
        self._thread = threading.Thread(
            target=self._run, args=(interval,), daemon=True,
            name=f"ping-{self.name}",
        )
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self, interval):
        while not self._stop.is_set():
            started = time.time()
            rtt = ping_once(self.name, self.timeout)
            ok = rtt is not None
            prev_ok = self.last_ok
            with self._lock:
                self.sent += 1
                if ok:
                    self.last_rtt = rtt
                else:
                    self.lost += 1
                self.last_ok = ok
                self.history.append({"t": started, "ok": ok, "rtt": rtt})
            if ok != prev_ok:
                if ok:
                    log.info("host %s: reachable (%.1f ms)", self.name, rtt)
                else:
                    log.warning("host %s: no response", self.name)
            self._stop.wait(max(0.05, interval - (time.time() - started)))

    def reset_counters(self):
        with self._lock:
            self.sent = 0
            self.lost = 0

    def status(self):
        with self._lock:
            loss_pct = (self.lost / self.sent * 100) if self.sent else 0.0
            return {
                "name": self.label,
                "sent": self.sent,
                "lost": self.lost,
                "loss_pct": round(loss_pct, 1),
                "last_ok": self.last_ok,
                "last_rtt": self.last_rtt,
                "history": list(self.history),
            }


class PingEngine:
    """Manages all host monitors; the host list and peers come from the mesh."""

    def __init__(self, interval=1.0, timeout=1, history_limit=DEFAULT_HISTORY):
        self.interval = interval
        self.timeout = timeout
        self.history_limit = history_limit
        self.mesh = None
        self._lock = threading.Lock()
        self._monitors = {}
        self._link_monitors = {}  # peer-id -> HostMonitor (link ping)
        self._api = None

    # -- Host management (the mesh owns the lists) --------------------------

    def sync_monitors(self, active_hosts):
        """Align monitors with the active host list (mesh callback)."""
        with self._lock:
            wanted = set(active_hosts)
            for name in list(self._monitors):
                if name not in wanted:
                    self._monitors.pop(name).stop()
                    log.info("monitor %s: stopped (host no longer active)", name)
            for name in wanted - set(self._monitors):
                monitor = HostMonitor(name, self.timeout, self.history_limit)
                monitor.start(self.interval)
                self._monitors[name] = monitor
                log.info("monitor %s: started", name)

    def host_names(self):
        with self._lock:
            return list(self._monitors)

    def add_host(self, name):
        name = validate_host(name)
        if self.mesh is None:
            raise RuntimeError("Mesh not initialized")
        log.info("host %s: adding locally", name)
        self.mesh.add_local(name)
        return name

    def remove_host(self, name):
        if self.mesh is None or not self.mesh.remove_local(name):
            raise KeyError(name)
        log.info("host %s: removing locally", name)

    # -- Link monitors (instance pings instance) ------------------------------

    def sync_link_monitors(self, peer_ids):
        """Align link pings with the peer pool (mesh callback)."""
        if self.mesh is None:
            return
        with self._lock:
            for pid in list(self._link_monitors):
                if pid not in peer_ids:
                    self._link_monitors.pop(pid).stop()
            for pid in peer_ids:
                if pid == self.mesh.name or pid in self._link_monitors:
                    continue
                target = self.mesh.peer_target(pid)
                if not target:
                    continue
                monitor = HostMonitor(target, self.timeout, self.history_limit,
                                      label=f"{self.mesh.name}\u2192{pid}")
                monitor.start(self.interval)
                self._link_monitors[pid] = monitor

    def _extra_payload(self):
        """Own measurements and link pings for the mesh sync."""
        with self._lock:
            measurements = {h: m.status() for h, m in self._monitors.items()}
            links = {f"{self.mesh.name}\u2192{pid}": m.status()
                     for pid, m in self._link_monitors.items()}
        return {"measurements": measurements, "links": links}

    def mesh_view(self):
        """Full view: peers + hosts + measurements/links per source."""
        view = self.mesh.status()
        with self._lock:
            measurements = {h: {self.mesh.name: m.status()}
                            for h, m in self._monitors.items()}
            links = {f"{self.mesh.name}\u2192{pid}": m.status()
                     for pid, m in self._link_monitors.items()}
        for pid, snap in self.mesh.peer_measurements().items():
            for host, status in snap.items():
                measurements.setdefault(host, {})[pid] = status
        for snap in self.mesh.peer_links().values():
            links.update(snap)
        view["measurements"] = measurements
        view["links"] = links
        return view

    def reset_counters(self, host=None):
        with self._lock:
            monitors = self._monitors
            if host is None:
                targets = list(monitors.values())
            else:
                monitor = monitors.get(host)
                if monitor is None:
                    raise KeyError(host)
                targets = [monitor]
        for monitor in targets:
            monitor.reset_counters()

    # -- Status ------------------------------------------------------------

    def status(self):
        with self._lock:
            monitors = list(self._monitors.values())
        return {
            "interval": self.interval,
            "timeout": self.timeout,
            "hosts": [m.status() for m in monitors],
        }

    def stop(self):
        with self._lock:
            monitors = list(self._monitors.values())
        for monitor in monitors:
            monitor.stop()

    # -- Status API --------------------------------------------------------

    def start_api(self, port, bind="127.0.0.1", tls_context=None):
        server = _ApiServer((bind, port), _ApiHandler)
        server.engine = self
        server.daemon_threads = True
        if tls_context:
            # TLS around the listening socket: handshake per connection
            server.socket = tls_context.wrap_socket(server.socket,
                                                    server_side=True)
        thread = threading.Thread(
            target=server.serve_forever, daemon=True, name="engine-api"
        )
        thread.start()
        self._api = server
        return server

    def stop_api(self):
        if self._api is not None:
            self._api.shutdown()
            self._api.server_close()
            self._api = None


# Upper bound for request bodies (sync payloads are typically < 100 KB;
# 2 MB leaves plenty of headroom for large host/trust lists)
MAX_BODY = 2 * 1024 * 1024


class _ApiServer(ThreadingHTTPServer):
    """API server: TLS handshake errors are only logged at debug level, no traceback.

    A plain-HTTP client against the TLS port (or vice versa) produces an
    SSLError during the handshake – that is an expected state, not a bug.
    """

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ssl.SSLError, ConnectionError)):
            log.debug("api: connection from %s failed: %s",
                      client_address, exc)
        else:
            super().handle_error(request, client_address)


class _ApiHandler(BaseHTTPRequestHandler):
    """Internal API of the engine: /status, /hosts, /reset, /mesh/*.

    Mesh sync endpoints authenticate peers via HMAC (see
    mesh.authenticate); all other endpoints are reachable only from localhost
    or with valid admin credentials.
    """

    def log_message(self, fmt, *args):
        # command/path may not exist on a malformed request line –
        # guard with getattr so logging cannot crash the error path
        log.debug("api: %s %s", getattr(self, "command", "?"),
                  getattr(self, "path", "?"))

    def _send_json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self, limit=MAX_BODY):
        """Read the body – robust and bounded (DoS protection).

        Returns None if Content-Length is invalid (400) or the limit is
        exceeded (413); the error has then already been answered.
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            self._send_json(400, {"error": "Invalid Content-Length"})
            return None
        if length > limit:
            self._send_json(413, {"error": f"Body too large (limit {limit})"})
            self.close_connection = True
            return None
        return self.rfile.read(length) if length else b""

    def _read_json(self):
        raw = self._read_body()
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except ValueError:
            return {}

    def _admin_or_local(self):
        """Non-mesh endpoints: only localhost or valid admin creds."""
        ip = self.client_address[0]
        if ip in ("127.0.0.1", "::1"):
            return True
        creds = getattr(self.server, "admin_auth", None)
        if creds and auth.check_basic(self.headers, creds[0], creds[1]):
            return True
        body = json.dumps({"error": "Admin authentication required"}
                          ).encode("utf-8")
        self.send_response(401)
        self.send_header("WWW-Authenticate", auth.challenge_header())
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    def do_GET(self):
        engine = self.server.engine
        path = urlparse(self.path).path
        if path == "/mesh/sync":
            self._mesh_sync_get()
            return
        if not self._admin_or_local():
            return
        if path == "/status":
            self._send_json(200, engine.status())
        elif path == "/mesh/state":
            self._send_json(200, engine.mesh.status())
        elif path == "/mesh/view":
            self._send_json(200, engine.mesh_view())
        else:
            self._send_json(404, {"error": "Unknown path"})

    def _mesh_sync_get(self):
        engine = self.server.engine
        mesh = engine.mesh
        mode, pid, via_anchor = mesh.authenticate(self.headers, b"")
        key = mesh.response_sign_key(via_anchor)
        if mode == "authorized":
            self._send_signed(200, mesh.sync_payload(), key)
        elif mode in ("pending", "join"):
            # Request: just register, NO data until approval.
            # GET carries no payload → no port/FP info; the peer's POST
            # (push) supplies both.
            mesh.register_pending(pid, None, None)
            self._send_signed(200, {"status": "pending"}, key)
        else:
            self._send_json(403, {"status": mode})

    def _peer_url(self, port=None):
        """URL of the counterpart (for pin/display): its IP and – if known
        from the payload – its engine port, not our own."""
        mesh = self.server.engine.mesh
        scheme = "https" if mesh.tls_enabled else "http"
        return f"{scheme}://{self.client_address[0]}:{port or mesh.port}"

    def do_POST(self):
        engine = self.server.engine
        path = urlparse(self.path).path
        if path == "/mesh/sync":
            self._mesh_sync_post()
            return
        if not self._admin_or_local():
            return
        data = self._read_json()
        if path == "/hosts":
            try:
                engine.add_host(data.get("host", ""))
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"ok": True})
        elif path == "/hosts/order":
            ok = engine.mesh.set_host_order(data.get("order"))
            self._send_json(200 if ok else 400,
                            {"ok": True} if ok
                            else {"error": "order must be a list"})
        elif path == "/hosts/mute":
            peer = data.get("peer")
            if peer is not None and peer != engine.mesh.name \
                    and peer not in engine.mesh.peers:
                self._send_json(400, {"error": f"Unknown peer: {peer}"})
                return
            ok = engine.mesh.mute_host(data.get("host", ""), peer)
            self._send_json(200 if ok else 404,
                            {"ok": True} if ok
                            else {"error": "Unknown or inactive host"})
        elif path == "/reset":
            host = data.get("host")
            try:
                engine.reset_counters(host)
            except KeyError:
                self._send_json(404, {"error": f"Unknown host: {host}"})
                return
            self._send_json(200, {"ok": True})
        elif path in ("/mesh/approve", "/mesh/reject", "/mesh/revoke"):
            self._peer_auth_action(path[len("/mesh/"):], data.get("id"))
        elif path == "/mesh/pin":
            ok, err = engine.mesh.add_pin(data.get("target", ""),
                                          data.get("fingerprint", ""),
                                          data.get("name"))
            self._send_json(200 if ok else 400,
                            {"ok": ok} if ok else {"error": err})
        else:
            self._send_json(404, {"error": "Unknown path"})

    def _mesh_sync_post(self):
        engine = self.server.engine
        mesh = engine.mesh
        raw = self._read_body()
        if raw is None:  # 400/413 already answered – don't read/verify anything
            return
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        mode, pid, via_anchor = mesh.authenticate(self.headers, raw)
        key = mesh.response_sign_key(via_anchor)
        if mode == "authorized":
            mesh.receive(data, client_ip=self.client_address[0], push=True,
                         expected_pid=pid)
            # Response carries our own trust state along (propagation)
            self._send_signed(200, mesh.sync_payload(), key)
        elif mode in ("pending", "join"):
            # Request: just register, NO data until approval
            claim = (data.get("claim") or {}).get("secret") \
                if isinstance(data.get("claim"), dict) else None
            fp = data.get("fingerprint")
            if not isinstance(fp, str) or not fp:
                fp = None
            peer_port = data.get("port")
            url = self._peer_url(peer_port) \
                if isinstance(peer_port, int) else None
            mesh.register_pending(pid, claim, url, fingerprint=fp)
            self._send_signed(200, {"status": "pending"}, key)
        elif mode in ("revoked", "rejected"):
            self._send_json(403, {"status": mode})
        else:
            log.warning("api: rejected invalid peer signature from %s",
                        pid or self.client_address[0])
            self._send_json(403, {"status": "invalid"})

    def _send_signed(self, code, obj, key):
        """Sync response with HMAC headers (so peers can verify us)."""
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        if key:
            for hkey, hvalue in auth.sign(self.server.engine.mesh.name,
                                          key, body).items():
                self.send_header(hkey, hvalue)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _peer_auth_action(self, action, pid):
        mesh = self.server.engine.mesh
        result = getattr(mesh, f"{action}_peer")(pid)
        if result is False:
            self._send_json(404, {"error": f"Unknown peer: {pid}"})
        elif result == "no-claim":
            self._send_json(409, {"error": "Peer has not submitted a secret "
                                           "yet – try again"})
        else:
            self._send_json(200, {"ok": True})

    def do_DELETE(self):
        engine = self.server.engine
        path = urlparse(self.path).path
        if path == "/mesh/pin":
            if not self._admin_or_local():
                return
            data = self._read_json()
            removed = engine.mesh.remove_pin(data.get("target", ""))
            self._send_json(200 if removed else 404,
                            {"ok": removed} if removed
                            else {"error": "Unknown pin"})
            return
        if path == "/hosts/mute":
            # Unmute (before the /hosts/<name> prefix: "mute" is not a host)
            if not self._admin_or_local():
                return
            data = self._read_json()
            peer = data.get("peer")
            if peer is not None and peer != engine.mesh.name \
                    and peer not in engine.mesh.peers:
                self._send_json(400, {"error": f"Unknown peer: {peer}"})
                return
            ok = engine.mesh.unmute_host(data.get("host", ""), peer)
            self._send_json(200 if ok else 404,
                            {"ok": True} if ok
                            else {"error": "Host is not muted"})
            return
        prefix = "/hosts/"
        if not path.startswith(prefix):
            self._send_json(404, {"error": "Unknown path"})
            return
        if not self._admin_or_local():
            return
        name = unquote(path[len(prefix):])
        try:
            engine.remove_host(name)
        except KeyError:
            self._send_json(404, {"error": f"Unknown host: {name}"})
            return
        self._send_json(200, {"ok": True})
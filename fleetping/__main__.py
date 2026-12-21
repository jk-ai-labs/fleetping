"""CLI entry point: `fleetping` (combined), `fleetping engine`, `fleetping web`."""

import argparse
import logging
import os
import socket
import sys
import threading
import time
import webbrowser

from . import auth, state, tls
from .engine import PingEngine, ping_once, validate_host
from .mesh import Mesh
from .web import run_web

log = logging.getLogger(__name__)

DEFAULT_ENGINE_PORT = 8791
DEFAULT_WEB_PORT = 8080


def _setup_logging(level_name, log_file):
    """Configure logging: stderr (default) or file."""
    handlers = []
    if log_file and log_file != "-":
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    else:
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=getattr(logging, level_name),
        format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
        force=True,
    )


def _add_common_args(parser, with_web):
    parser.add_argument("hosts", nargs="*", metavar="HOST",
                        help="hosts to monitor (if omitted: hosts from the last run)")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="Ping interval in seconds (default: 1)")
    parser.add_argument("--timeout", type=int, default=1,
                        help="Ping timeout in seconds (default: 1)")
    parser.add_argument("--name", default=socket.gethostname(),
                        help="Instance name in the mesh (default: hostname)")
    parser.add_argument("--peer", action="append", default=[], metavar="URL",
                        help="Peer URL (engine API) to join; connections are "
                             "only established to these URLs (can be given "
                             "multiple times). Other instances are learned via "
                             "gossip and announced via relay, but not "
                             "contacted directly")
    parser.add_argument("--sync-interval", type=float, default=5.0,
                        help="Seconds between mesh sync runs (default: 5)")
    parser.add_argument("--engine-port", type=int, default=DEFAULT_ENGINE_PORT,
                        help=f"Port of the engine API (default: {DEFAULT_ENGINE_PORT})")
    parser.add_argument("--engine-bind", "--bind", dest="engine_bind",
                        default="127.0.0.1",
                        help="Bind address of the engine API (default: 127.0.0.1; "
                             "use 0.0.0.0 or the specific IP to allow access from "
                             "other machines)")
    parser.add_argument("--log-level", default="INFO",
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
                        help="Log level (default: INFO)")
    parser.add_argument("--log-file", default=None, metavar="PATH",
                        help="Log file (default: stderr, '-' = stderr)")
    parser.add_argument("--trust-anchor", default=None, metavar="SECRET",
                        help="Trust anchor (root secret) for peer auth; must be "
                             "identical on all instances. Prefer via env "
                             "FLEETPING_TRUST_ANCHOR or --trust-anchor-file "
                             "(a CLI value would otherwise show up in the process list)")
    parser.add_argument("--trust-anchor-file", default=None, metavar="PATH",
                        help="File containing the trust anchor")
    parser.add_argument("--tls", action="store_true",
                        help="TLS on the engine port (default – only for "
                             "backward compatibility; disable with --no-tls)")
    parser.add_argument("--no-tls", action="store_true",
                        help="Disable TLS on the engine port "
                             "(plain-HTTP mesh; only on trusted networks, "
                             "e.g. Tailscale)")
    parser.add_argument("--tls-cert", default=None, metavar="PATH",
                        help="Existing certificate instead of the generated one")
    parser.add_argument("--tls-key", default=None, metavar="PATH",
                        help="Private key file for the certificate (with --tls-cert)")
    parser.add_argument("--peer-pin", action="append", default=[],
                        metavar="TARGET=SHA256:...",
                        help="TLS fingerprint pin for a peer URL "
                             "(host:port=sha256:..); can be given multiple times and "
                             "is persistent – alternatively manage in the GUI")
    parser.add_argument("--require-pin", action="store_true",
                        help="Refuse https:// peers without a pin on first contact "
                             "(hardening opt-in; without it the first contact "
                             "bootstraps the pin via TOFU)")
    parser.add_argument("--admin-user", default="admin",
                        help="Admin user for the engine API/web GUI (default: admin)")
    parser.add_argument("--admin-pass-file", default=None, metavar="PATH",
                        help="File containing the admin password (otherwise env "
                             "FLEETPING_ADMIN_PASS or generated)")
    if with_web:
        parser.add_argument("--web-port", type=int, default=DEFAULT_WEB_PORT,
                            help=f"Port of the web GUI (default: {DEFAULT_WEB_PORT})")
        parser.add_argument("--web-bind", default="127.0.0.1",
                            help="Bind address of the web GUI (default: 127.0.0.1)")
        parser.add_argument("--no-browser", action="store_true",
                            help="Do not open the browser automatically")


def _parse_combined(argv):
    parser = argparse.ArgumentParser(
        prog="fleetping",
        description="Ping tool with web GUI (engine + web combined).",
    )
    _add_common_args(parser, with_web=True)
    return parser.parse_args(argv)


def _parse_engine(argv):
    parser = argparse.ArgumentParser(
        prog="fleetping engine",
        description="Start only the ping engine (status API on localhost).",
    )
    _add_common_args(parser, with_web=False)
    return parser.parse_args(argv)


def _parse_web(argv):
    parser = argparse.ArgumentParser(
        prog="fleetping web",
        description="Start only the web GUI (connect to a running engine).",
    )
    parser.add_argument("--web-port", type=int, default=DEFAULT_WEB_PORT,
                        help=f"Port of the web GUI (default: {DEFAULT_WEB_PORT})")
    parser.add_argument("--web-bind", default="127.0.0.1",
                        help="Bind address of the web GUI (default: 127.0.0.1)")
    parser.add_argument("--engine-url", default=f"http://127.0.0.1:{DEFAULT_ENGINE_PORT}",
                        help=f"Base URL of the engine API (default: {DEFAULT_ENGINE_PORT})")
    parser.add_argument("--log-level", default="INFO",
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
                        help="Log level (default: INFO)")
    parser.add_argument("--log-file", default=None, metavar="PATH",
                        help="Log file (default: stderr, '-' = stderr)")
    parser.add_argument("--admin-user", default="admin",
                        help="Admin user for the web GUI (default: admin)")
    parser.add_argument("--admin-pass-file", default=None, metavar="PATH",
                        help="File containing the admin password (otherwise env "
                             "FLEETPING_ADMIN_PASS or generated)")
    parser.add_argument("--peer-pin", action="append", default=[],
                        metavar="TARGET=SHA256:...",
                        help="TLS fingerprint pin for an https:// engine "
                             "URL (host:port=sha256:..); persistent in "
                             "pins.json")
    return parser.parse_args(argv)


def _initial_hosts(cli_hosts):
    """CLI hosts take precedence; otherwise the hosts from the last run."""
    initial = state.load_hosts_dict()
    if cli_hosts:
        for raw in cli_hosts:
            initial[validate_host(raw)] = {"state": "active", "ts": time.time()}
        state.save_hosts(initial)
    return initial


def _resolve_trust_anchor(args):
    """Trust anchor from CLI, file or env (priority in this order)."""
    if getattr(args, "trust_anchor", None):
        return args.trust_anchor.strip() or None
    path = getattr(args, "trust_anchor_file", None)
    if path:
        try:
            with open(os.path.expanduser(path), encoding="utf-8") as f:
                value = f.read().strip()
            if value:
                return value
        except OSError as exc:
            log.warning("trust-anchor file %s not readable: %s", path, exc)
    return os.environ.get("FLEETPING_TRUST_ANCHOR", "").strip() or None


def _warn_open_join(bind, anchor):
    """Without a trust anchor: clearly announce open join mode.

    Since requests only receive data after GUI approval, a non-loopback bind
    without an anchor is acceptable – startup is no longer refused, but it is
    logged prominently.
    """
    if anchor:
        return
    log.warning("no trust anchor set – open join mode: requests "
                "(name + IP) appear in the GUI and need approval. "
                "Bind: %s", bind)


def _apply_peer_pins(entries):
    """Adopt --peer-pin entries persistently into pins.json."""
    for entry in entries or []:
        target, sep, fp = entry.partition("=")
        if not sep:
            log.warning("--peer-pin %r ignored – expected TARGET=sha256:...",
                        entry)
            continue
        ok, err = tls.add_pin(tls.load_pins(), target, fp)
        if not ok:
            log.warning("--peer-pin %r ignored: %s", entry, err)




def _setup_tls(args):
    """TLS configuration from the CLI flags; None if not enabled.

    ``--tls`` (or --tls-cert + --tls-key) enables TLS on the engine port;
    the certificate is generated via openssl on first start.
    ``--peer-pin`` entries are adopted persistently into pins.json.
    """
    _apply_peer_pins(getattr(args, "peer_pin", None))
    if getattr(args, "no_tls", False):
        log.warning("tls: disabled (--no-tls) – mesh sync runs in "
                    "plaintext; only use on trusted networks")
        return None
    try:
        cert, key = tls.ensure_cert(args.name,
                                    cert=getattr(args, "tls_cert", None),
                                    key=getattr(args, "tls_key", None))
    except (RuntimeError, OSError) as exc:
        log.error("tls: %s – TLS stays OFF", exc)
        return None
    setup = tls.Setup(cert, key, tls.fingerprint_pem(cert))
    log.info("tls: engine port encrypted with TLS – fingerprint of this "
             "instance: %s (pinned automatically when a peer is approved)",
             setup.fingerprint)
    plain = [u for u in getattr(args, "peer", []) if u.startswith("http://")]
    if plain:
        log.warning("tls active – --peer-URLs %s use http://; switch to "
                    "https:// (the peer port is the same)",
                    ", ".join(plain))
    return setup


def _run_web_server(server, engine_url, bind, port, no_browser):
    url = f"http://{bind}:{port}"
    print(f"Web GUI:    {url}  (engine: {engine_url})", flush=True)
    if not no_browser:
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    mode = "combined"
    if argv and argv[0] in ("engine", "web"):
        mode, argv = argv.pop(0), argv

    # -- Web only ----------------------------------------------------------
    if mode == "web":
        args = _parse_web(argv)
        _setup_logging(args.log_level, args.log_file)
        _apply_peer_pins(getattr(args, "peer_pin", None))
        admin = auth.resolve_admin(args.admin_user, args.admin_pass_file)
        try:
            server = run_web(args.engine_url, args.web_port, args.web_bind,
                             admin_auth=(admin[0], admin[1]))
        except OSError:
            print(f"Error: port {args.web_port} is already in use.",
                  file=sys.stderr, flush=True)
            return 1
        _run_web_server(server, args.engine_url, args.web_bind,
                        args.web_port, no_browser=False)
        return 0

    # -- Engine (alone or combined) ----------------------------------------
    args = _parse_combined(argv) if mode == "combined" else _parse_engine(argv)
    _setup_logging(args.log_level, args.log_file)
    log.info("start: mode=%s, instance=%s, engine port=%s",
             mode, args.name, args.engine_port)
    _warn_open_join(args.engine_bind, _resolve_trust_anchor(args))
    # Self-test: the ping invocation must work on this system – platform
    # differences (e.g. macOS vs. Linux ping flags) are caught immediately
    # instead of hiding as "all hosts down"
    selftest_rtt = ping_once("127.0.0.1", args.timeout)
    if selftest_rtt is None:
        log.warning("ping self-test (127.0.0.1) failed – the ping invocation "
                    "does not work on this system; check the failed ping command "
                    "with --log-level DEBUG")
    else:
        log.info("ping self-test ok (%.2f ms)", selftest_rtt)
    initial = _initial_hosts(args.hosts)
    tls_setup = _setup_tls(args)
    engine = PingEngine(interval=args.interval, timeout=args.timeout)
    mesh = Mesh(args.name, args.engine_port, peer_urls=args.peer,
                interval=args.sync_interval, initial=initial,
                on_hosts=engine.sync_monitors,
                on_peers=engine.sync_link_monitors,
                extra_payload=engine._extra_payload,
                trust_anchor=_resolve_trust_anchor(args),
                tls_context=tls_setup.context if tls_setup else None,
                tls_fingerprint=tls_setup.fingerprint if tls_setup else None,
                require_pin=getattr(args, "require_pin", False))
    engine.mesh = mesh
    engine.sync_monitors(mesh.active_hosts())
    engine.sync_link_monitors(mesh.peer_ids())
    # Admin credentials even in engine-only mode: the engine gates require
    # valid credentials for non-localhost access (e.g. a web proxy on
    # another machine)
    admin = auth.resolve_admin(args.admin_user, args.admin_pass_file)
    try:
        api = engine.start_api(args.engine_port, args.engine_bind,
                               tls_context=tls_setup.context if tls_setup
                               else None)
    except OSError:
        print(f"Error: port {args.engine_port} is already in use.",
              file=sys.stderr, flush=True)
        return 1
    if admin:
        api.admin_auth = (admin[0], admin[1])
    mesh.start()

    active = mesh.active_hosts()
    print(f"Engine:     {args.name}, {len(active)} host(s), "
          f"interval {args.interval}s, timeout {args.timeout}s  "
          f"(API: {'https' if tls_setup else 'http'}://127.0.0.1:"
          f"{args.engine_port})", flush=True)
    if not active:
        print("No hosts – add them via the web GUI or pass hosts as "
              "arguments.", flush=True)

    if mode == "engine":
        try:
            threading.Event().wait()  # until Ctrl+C
        except KeyboardInterrupt:
            pass
        finally:
            mesh.stop()
            engine.stop()
            engine.stop_api()
        return 0

    # -- Combined: engine + web in one process ------------------------------
    web_url = f"{'https' if tls_setup else 'http'}://127.0.0.1:{args.engine_port}"
    try:
        server = run_web(web_url, args.web_port, args.web_bind,
                         admin_auth=(admin[0], admin[1]) if admin else None)
    except OSError:
        print(f"Error: port {args.web_port} is already in use.",
              file=sys.stderr, flush=True)
        mesh.stop()
        engine.stop()
        engine.stop_api()
        return 1
    try:
        _run_web_server(server, web_url, args.web_bind, args.web_port,
                        no_browser=args.no_browser)
    finally:
        mesh.stop()
        engine.stop()
        engine.stop_api()
    return 0


if __name__ == "__main__":
    sys.exit(main())

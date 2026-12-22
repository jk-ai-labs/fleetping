"""Mesh: multiple fleetping instances share the host list.

Connections (push + pull) are established exclusively to the explicitly
configured --peer URLs. Additionally learned peers (via gossip or as a
push source) are only tracked and displayed.

Convergence despite star topologies: every sync payload contains, besides
its own state, also snapshots of other peers (relay). Whoever knows a peer
directly carries its measurements along -- so data also reaches instances
that have only configured an intermediary peer.

Host entries carry a timestamp and a state (active/removed); when merging,
the newer entry wins (tombstone principle, latest-wins).
"""

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

from . import auth, state, tls
from .engine import validate_host

# Caps against memory/process DoS from hostile or broken payloads:
# entries beyond the limit are dropped (warned once per cap)
MAX_HOSTS = 500        # hosts total (active + removed)
MAX_PEERS = 50         # peer entries
MAX_PENDING = 50       # open authorization requests
MAX_DENIED = 50        # denied peers
MAX_RELAY = 50         # peer snapshots in _peer_meas/_peer_links
MAX_SNAPSHOT_KEYS = 500  # hosts/links per snapshot
MAX_HISTORY = 300      # history entries per status (like the own ring buffer)
MAX_MUTE_PEERS = 64    # instances with mute entries
MAX_MUTE_HOSTS = 600   # muted hosts per instance

log = logging.getLogger(__name__)

SYNC_PATH = "/mesh/sync"
PRUNE_AFTER = 600  # seconds without contact: remove learned peer
UNREACHABLE_WARN_EVERY = 60  # seconds: minimum spacing for "unreachable" warnings


def _latest_ts(status):
    """Newest history timestamp of a status snapshot (0.0 if none)."""
    if not isinstance(status, dict):
        return 0.0
    hist = status.get("history")
    try:
        return float(hist[-1].get("t", 0.0)) if hist else 0.0
    except (AttributeError, TypeError, ValueError):
        return 0.0


class Mesh:
    """Manages the host list (union across all instances) and peers."""

    def __init__(self, name, port, peer_urls=(), interval=5.0, initial=None,
                 on_hosts=None, on_peers=None, extra_payload=None,
                 trust_anchor=None, store_dir=None,
                 tls_context=None, tls_fingerprint=None, require_pin=False):
        self.name = name
        self.port = port
        self.interval = interval
        self._on_hosts = on_hosts
        self._on_peers = on_peers
        self.extra_payload = extra_payload
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        # Trust anchor (root secret): without it, open mode (no peer auth)
        self.trust_anchor = trust_anchor or None
        self._auth_enabled = bool(trust_anchor)
        # Opt-in hardening: refuse https peer URLs without a pin (--require-pin)
        self._require_pin = bool(require_pin)
        # Own instance secret + trust table (persisted, 0600)
        self._store_dir = store_dir
        self._own_secret = auth.load_instance_secret(store_dir)
        self._own_ts = time.time()
        self.trust = auth.load_trust(store_dir)
        # TLS (optional): outgoing syncs then run only with https pinning
        self._tls_context = tls_context
        self.tls_fingerprint = tls_fingerprint
        self.pins = tls.load_pins(store_dir)
        # Requests (ephemeral), denials (sticky until "allow again")
        self.pending = {}
        self.denied = {}
        self._cap_warned = set()  # cap warnings already logged
        self._waiting_noted = {}  # url -> timestamp (throttled "pending" notice)
        # host -> {"state": "active"|"removed", "ts": float}
        self.hosts = dict(initial or {})
        # Host order per instance (GUI drag&drop), persisted
        self.host_order = state.load_order()
        # Shared mute state: instance -> {host: ts}. Propagated mesh-wide
        # (latest-wins per (instance, host)); the target instance stops/
        # starts its monitors accordingly. Old per-instance list format
        # migrates to a map owned by this instance.
        raw_mutes = state.load_mutes()
        if isinstance(raw_mutes, list):
            self.mutes = ({self.name: {h: {"ts": time.time(), "on": True}
                                       for h in raw_mutes}}
                          if raw_mutes else {})
        else:
            self.mutes = self._sanitize_mutes(raw_mutes)
        # peer-id -> {"urls": set[str], "last_seen": float, "last_contact": float}
        self.peers = {}
        # Peer snapshots (per peer, the last state received):
        # peer-id -> {host: status} resp. peer-id -> {"src→dst": status}
        self._peer_meas = {}
        self._peer_links = {}
        # Bootstrap URLs from --peer: kept permanently and retried as soon
        # as no peer entry references them anymore
        self._bootstrap = set(peer_urls)
        # Throttle for "peer unreachable" warnings: url -> timestamp
        self._warned_unreachable = {}
        if initial:
            state.save_hosts(self.hosts, self.host_order, self.mutes)

    # -- local changes (CLI/GUI) ----------------------------------------

    def add_local(self, host):
        with self._lock:
            cur = self.hosts.get(host)
            if cur and cur["state"] == "active":
                return
            self.hosts[host] = {"state": "active", "ts": time.time()}
        self._changed()

    def remove_local(self, host):
        with self._lock:
            cur = self.hosts.get(host)
            if not cur or cur["state"] != "active":
                return False
            self.hosts[host] = {"state": "removed", "ts": time.time()}
            # Mute entries for a removed host are meaningless – tombstone
            # them (on: False) so a stale "on" from a peer cannot
            # resurrect them if the host comes back
            now = time.time()
            for pid, entry in self.mutes.items():
                for h in list(entry):
                    if h == host:
                        entry[h] = {"ts": now, "on": False}
        self._changed()
        return True

    @staticmethod
    def _sanitize_mutes(raw):
        """Clean a raw mute map: {instance: {host: {"ts": float,
        "on": bool}}}. Accepts the older numeric-ts form (PR #4) and
        migrates it to ``on: True``. Unmute is a tombstone (``on:
        False``) so the removal propagates mesh-wide (latest-wins)."""
        out = {}
        if not isinstance(raw, dict):
            return out
        for pid, hosts in list(raw.items())[:MAX_MUTE_PEERS]:
            if not isinstance(pid, str) or not pid or not isinstance(hosts, dict):
                continue
            clean = {}
            for h, val in list(hosts.items())[:MAX_MUTE_HOSTS]:
                if not isinstance(h, str) or not h:
                    continue
                if isinstance(val, dict):
                    ts, on = val.get("ts"), bool(val.get("on"))
                else:  # older numeric format: presence == muted
                    ts, on = val, True
                try:
                    ts = float(ts)
                except (TypeError, ValueError):
                    continue
                clean[h] = {"ts": ts, "on": on}
            if clean:
                out[pid] = clean
        return out

    def mute_host(self, host, pid=None):
        """Mute pinging `host` for instance `pid` (default: this instance).

        Shared mesh state: propagates to all instances (latest-wins per
        (instance, host)); the target instance stops its monitor there.
        The host stays in the shared host list.
        """
        pid = pid or self.name
        with self._lock:
            cur = self.hosts.get(host)
            if not cur or cur["state"] != "active":
                return False
            entry = self.mutes.setdefault(pid, {})
            if entry.get(host, {}).get("on"):
                return False
            entry[host] = {"ts": time.time(), "on": True}
        log.info("mesh: host %s muted for instance %s%s", host, pid,
                 "" if pid == self.name else " (remote mute)")
        self._changed()
        return True

    def unmute_host(self, host, pid=None):
        """Resume pinging `host` for instance `pid` (default: this one).

        Writes a tombstone (``on: False``) instead of deleting the entry,
        so the removal propagates to the other instances.
        """
        pid = pid or self.name
        with self._lock:
            entry = self.mutes.get(pid)
            if not entry or not entry.get(host, {}).get("on"):
                return False
            entry[host] = {"ts": time.time(), "on": False}
        log.info("mesh: host %s unmuted for instance %s%s", host, pid,
                 "" if pid == self.name else " (remote unmute)")
        self._changed()
        return True

    def shared_active_hosts(self):
        """All active hosts of the shared list, in persisted order
        (drag&drop). Hosts not yet in the order are appended at the end."""
        with self._lock:
            active = [h for h, m in self.hosts.items()
                      if m["state"] == "active"]
        active_set = set(active)
        ordered = [h for h in self.host_order if h in active_set]
        ordered += [h for h in active if h not in set(ordered)]
        return ordered

    def active_hosts(self):
        """Shared active hosts minus the ones muted for this instance
        (the list the monitors follow)."""
        shared = self.shared_active_hosts()
        with self._lock:
            mine = self.mutes.get(self.name, {})
        return [h for h in shared
                if not mine.get(h, {}).get("on")]

    def set_host_order(self, order):
        """Set the host order (GUI): validate, apply, save."""
        if not isinstance(order, list):
            return False
        with self._lock:
            active = [h for h, m in self.hosts.items()
                      if m["state"] == "active"]
            active_set = set(active)
            seen = set()
            new_order = []
            for h in order:
                if isinstance(h, str) and h in active_set and h not in seen:
                    seen.add(h)
                    new_order.append(h)
            new_order += [h for h in active if h not in seen]
            self.host_order = new_order
            snapshot = {h: dict(m) for h, m in self.hosts.items()}
        state.save_hosts(snapshot, new_order, self.mutes)
        return True

    def _changed(self, message=None):
        active = self.active_hosts()
        with self._lock:
            snapshot = {h: dict(m) for h, m in self.hosts.items()}
        state.save_hosts(snapshot, self.host_order, self.mutes)
        if message:
            log.info("%s", message)
        else:
            log.info("mesh: host list changed (active: %s)",
                     ", ".join(active) if active else "–")
        if self._on_hosts:
            self._on_hosts(active)

    # -- peer table ---------------------------------------------------------

    def _known_urls(self):
        """All URLs referenced by current peer entries."""
        urls = set()
        for entry in self.peers.values():
            urls |= entry["urls"]
        return urls

    def _register_source(self, pid, url):
        if not pid or pid == self.name:
            return
        entry = self.peers.get(pid)
        if entry is None:
            if len(self.peers) >= MAX_PEERS:
                self._warn_cap("peers", MAX_PEERS)
                return
            entry = self.peers.setdefault(pid, {"urls": set(),
                                                "last_seen": time.time(),
                                                "last_contact": 0.0,
                                                "push_seen": 0.0})
            log.info("mesh: learned peer %s (%s)", pid, url)
        if url:
            entry["urls"].add(url)

    def _merge_peer_entry(self, peer):
        pid = peer.get("id")
        if not pid or pid == self.name:
            return
        entry = self.peers.get(pid)
        if entry is None:
            if len(self.peers) >= MAX_PEERS:
                self._warn_cap("peers", MAX_PEERS)
                return
            entry = self.peers.setdefault(pid, {"urls": set(),
                                                "last_seen": time.time(),
                                                "last_contact": 0.0,
                                                "push_seen": 0.0})
            log.info("mesh: learned peer %s via gossip (%s)",
                     pid, ", ".join(peer.get("urls", [])) or "–")
        for url in peer.get("urls", []):
            entry["urls"].add(url)
        # Gossip counts as proof of life (the reporting peer knows the
        # entry and maintains it itself via prune); otherwise peers learned
        # via gossip without direct contact would be constantly
        # removed/re-learned.
        entry["last_seen"] = time.time()

    # -- peer authorization -------------------------------------------------

    def authenticate(self, headers, body):
        """(mode, pid, via_anchor) for an incoming sync request.

        mode: ``authorized``, ``join`` (request without signature -- only
        without an anchor), ``revoked``/``rejected`` (denied/revoked),
        ``invalid``.

        Anchor mode: the trust anchor is a **shared secret and the
        authorization itself** -- a request with a valid anchor signature
        is authorized immediately (no pending queue, no GUI approval).
        A local revoke or reject overrides this: revoked/denied pids are
        refused even with a valid anchor signature (kill switch; "Allow
        again" in the GUI lifts it).

        ``via_anchor``: True when the request was verified with the trust
        anchor because the peer does not (yet) know its instance secret
        (adoption sync). The engine then signs the response with the
        anchor so the peer can verify it with the key it holds.

        Without a trust anchor (open-join mode): ``join`` is the normal
        join path -- the request is not cryptographically verified (pure
        name declaration via header), but gets **no data** until the admin
        has approved it in the GUI.
        """
        pid = headers.get("X-Fleetping-Id")
        if not pid:
            # Without an anchor: even unlabeled requests are only requests
            return (("join" if not self._auth_enabled else "invalid"),
                    None, False)
        with self._lock:
            entry = self.trust.get(pid)
            secret = entry.get("secret") if entry else None
            status = entry.get("status") if entry else None
            denied = pid in self.denied
        if not self._auth_enabled:
            # -- Open-join mode (no anchor): GUI approval gate --
            if status == "authorized" and secret:
                ok, _ = auth.verify_sig(headers, secret, body)
                # No fallback key: an unresolved signature under an
                # authorized name is invalid (not passed through as join --
                # otherwise impersonation would be possible)
                return ("authorized" if ok else "invalid"), pid, False
            if status == "revoked" and secret:
                ok, _ = auth.verify_sig(headers, secret, body)
                # Still signs with the old secret: refused; dropped it:
                # new request (admin can approve again)
                return ("revoked" if ok else "join"), pid, False
            return ("rejected" if denied else "join"), pid, False
        # -- Anchor mode: the anchor is the authorization --
        # Local decisions override: a revoked or denied pid is refused even
        # with a valid anchor signature (kill switch).
        if status == "revoked":
            return "revoked", pid, False
        if denied:
            return "rejected", pid, False
        if status == "authorized" and secret:
            ok, _ = auth.verify_sig(headers, secret, body)
            if ok:
                return "authorized", pid, False
            # Adoption: the peer does not know our secret yet and signs
            # with the anchor. The payload (incl. the trust directory) is
            # delivered so it can take over the secret. Only with a valid
            # anchor signature -- whoever lacks the anchor gets through.
            ok, _ = auth.verify_sig(headers, self.trust_anchor, body)
            if ok:
                log.info("mesh: peer %s still signs with the anchor – secret "
                         "will be taken over (adoption sync)", pid)
                return "authorized", pid, True
            return "invalid", pid, False
        # Unknown pid: a valid anchor signature IS the approval -- no
        # manual authorization needed in anchor mode. The secret takeover
        # happens via the trust directory in the (anchor-verified)
        # exchange; the response is signed with the anchor (via_anchor).
        ok, _ = auth.verify_sig(headers, self.trust_anchor, body)
        if not ok:
            return "invalid", pid, False
        log.info("mesh: anchor-authorized peer %s (anchor mode: the anchor "
                 "signature is the approval)", pid)
        return "authorized", pid, True

    def register_pending(self, pid, claim_secret=None, url=None,
                         fingerprint=None):
        """Record a request from an unknown/unauthorized peer."""
        if not pid or pid == self.name:
            return
        now = time.time()
        with self._lock:
            entry = self.pending.get(pid)
            if entry is None:
                if len(self.pending) >= MAX_PENDING:
                    self._warn_cap("pending", MAX_PENDING)
                    return
                self.pending[pid] = {"since": now, "last": now,
                                     "urls": set(), "claim": None,
                                     "fingerprint": None}
                log.info("mesh: peer %s requests authorization (%s)",
                         pid, url or "–")
            entry = self.pending[pid]
            entry["last"] = now
            if url:
                entry["urls"].add(url)
            if claim_secret and not entry["claim"]:
                entry["claim"] = claim_secret
            if fingerprint and not entry["fingerprint"]:
                entry["fingerprint"] = fingerprint

    def reject_peer(self, pid):
        with self._lock:
            entry = self.pending.pop(pid, None)
            if entry is None:
                return False
            # Sticky: remember the request claim so the peer does not get
            # straight through again ("allow again" lifts the denial)
            if pid not in self.denied and len(self.denied) >= MAX_DENIED:
                self._warn_cap("denied", MAX_DENIED)
                return False
            self.denied[pid] = {"claim": entry.get("claim"),
                                "since": time.time()}
        log.info("mesh: denied peer %s", pid)
        return True

    def approve_peer(self, pid):
        """Approve: True, False (no request) or 'no-claim'."""
        with self._lock:
            entry = self.pending.pop(pid, None)
            if entry is None:
                entry = self.denied.pop(pid, None)
                if entry is None:
                    # Lift a revoke: a revoked trust entry becomes
                    # authorized again (its secret is already known --
                    # also the way to re-admit peers in anchor mode,
                    # where the revoke overrides the anchor)
                    t = self.trust.get(pid)
                    if t is not None and t.get("status") == "revoked":
                        t["status"] = "authorized"
                        t["ts"] = time.time()
                        auth.save_trust(self.trust, self._store_dir)
                        log.info("mesh: peer %s allowed again "
                                 "(revoke lifted)", pid)
                        return True
                    return False
                from_pending = False
            else:
                from_pending = True
            claim = entry.get("claim")
            if not claim:
                if from_pending:
                    self.pending[pid] = entry  # put back: secret missing
                return "no-claim"
            self.trust[pid] = {"secret": claim, "status": "authorized",
                               "ts": time.time()}
            auth.save_trust(self.trust, self._store_dir)
        log.info("mesh: authorized peer %s", pid)
        # Automatically pin the TLS fingerprint from the request -- copying
        # out-of-band is no longer needed; TOFU only covers the very first
        # contact in both directions before a request existed
        fp = entry.get("fingerprint")
        urls = sorted(entry.get("urls") or ())
        if fp and urls:
            ok, _err = tls.add_pin(self.pins, tls.pin_key(urls[0]), fp,
                                   None, self._store_dir)
            if ok:
                log.info("mesh: auto-pinned peer %s (%s)",
                         pid, tls.pin_key(urls[0]))
        return True

    def revoke_peer(self, pid):
        with self._lock:
            entry = self.trust.get(pid)
            if entry is None:
                return False
            entry["status"] = "revoked"
            entry["ts"] = time.time()
            auth.save_trust(self.trust, self._store_dir)
        log.warning("mesh: revoked peer %s – syncs will be rejected", pid)
        return True

    # -- merge ------------------------------------------------------------------

    def _warn_cap(self, name, limit):
        """Warn about a cap only once per process."""
        if name not in self._cap_warned:
            self._cap_warned.add(name)
            log.warning("mesh: limit %s=%d reached – further entries from "
                        "foreign payloads will be dropped", name, limit)

    def _merge_hosts(self, remote):
        """Take over newer entries (per host, the higher timestamp wins).

        Robust against hostile/broken payloads: hostnames are validated as
        in add_host (no argument-injection vector), ts must be numeric
        (otherwise the entry is dropped: no TypeError in comparisons, no
        garbage ts persisted), and the host count is bounded.
        """
        changed = False
        skipped = 0
        if not isinstance(remote, dict):
            return False
        with self._lock:
            for host, meta in remote.items():
                if not isinstance(meta, dict) or "ts" not in meta:
                    skipped += 1
                    continue
                try:
                    ts = float(meta["ts"])
                except (TypeError, ValueError):
                    skipped += 1
                    continue
                try:
                    host = validate_host(host)
                except ValueError:
                    skipped += 1
                    continue
                state_val = meta.get("state", "active")
                if state_val not in ("active", "removed"):
                    state_val = "active"
                if host not in self.hosts and len(self.hosts) >= MAX_HOSTS:
                    self._warn_cap("hosts", MAX_HOSTS)
                    skipped += 1
                    continue
                cur = self.hosts.get(host)
                if cur is None or ts > cur["ts"]:
                    self.hosts[host] = {"state": state_val, "ts": ts}
                    changed = True
        if skipped:
            log.debug("mesh: dropped %d host entries of the peer "
                      "(invalid or over limit)", skipped)
        return changed

    # -- sync loop ---------------------------------------------------------------

    def start(self):
        log.info("mesh: %s starting (port %s, sync every %ss, bootstrap peers: %s)",
                 self.name, self.port, self.interval,
                 ", ".join(sorted(self._bootstrap)) or "none")
        if not self._bootstrap:
            log.warning("mesh: %s has no --peer URLs configured – the "
                        "instance actively contacts nobody and receives "
                        "data only if other instances contact it themselves "
                        "(push/pull); for active mesh participation specify "
                        "--peer <url>", self.name)
        if not self._auth_enabled:
            log.warning("mesh: no trust anchor – open join mode: "
                        "anyone reaching the engine port can submit a "
                        "request (name + IP), but receives data only after "
                        "approval in the GUI (mesh tab → peer authorization). "
                        "For cryptographically verified requests, set a "
                        "trust anchor (env FLEETPING_TRUST_ANCHOR)")
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="mesh-sync")
        self._thread.start()

    def stop(self):
        log.debug("mesh: stop")
        self._stop.set()

    def _run(self):
        while not self._stop.wait(self.interval):
            # No broken payload may permanently kill the sync thread
            try:
                self._tick()
            except Exception:
                log.exception("mesh: unexpected error in sync run – "
                              "next run follows")

    def _tick(self):
        now = time.time()
        with self._lock:
            # remove learned peers without long contact (partition protection);
            # --peer URLs survive this, they are kept separately in _bootstrap
            stale = [pid for pid, e in self.peers.items()
                     if now - e["last_seen"] > PRUNE_AFTER]
            for pid in stale:
                del self.peers[pid]
                self._peer_meas.pop(pid, None)
                self._peer_links.pop(pid, None)
                log.info("mesh: removed peer %s (no contact for > %ss)",
                         pid, PRUNE_AFTER)
            dial = sorted(self._bootstrap)

        # Only explicitly configured --peer URLs are dialed. Peers learned
        # via gossip/push are only tracked: their data reaches us via their
        # push/pull, their state reaches other instances via relay.
        for url in dial:
            self._exchange(url)

        if self._on_peers:
            self._on_peers(sorted(self.peers))

    def _exchange(self, url):
        """Push + pull to one URL; True on successful pull."""
        self._push(url)
        return self._pull(url)

    # -- HTTP participation -------------------------------------------------------------

    def sync_payload(self):
        with self._lock:
            payload = {
                "self": self.name,
                "port": self.port,
                "peers": [{"id": pid, "urls": sorted(e["urls"])}
                          for pid, e in self.peers.items() if pid != self.name],
                "hosts": {h: dict(m) for h, m in self.hosts.items()},
                # Trust directory: own secret (so recipients can verify us)
                # plus the secrets/status of all peers -- authorizations
                # propagate mesh-wide this way (latest-wins per ts).
                "trust": self._trust_entries(),
                # Shared mute state (instance -> {host: ts}), latest-wins
                # per (instance, host)
                "mutes": {p: dict(e) for p, e in self.mutes.items()},
                # Own TLS fingerprint: the recipient can display it on the
                # request and automatically pin it on approval
                "fingerprint": self.tls_fingerprint,
                # Relay: share snapshots of other peers so that star
                # topologies (instance only dials one intermediary)
                # converge too. The recipient filters out itself and
                # the sender.
                "relay": {
                    "measurements": {pid: dict(s)
                                     for pid, s in self._peer_meas.items()},
                    "links": {pid: dict(s)
                              for pid, s in self._peer_links.items()},
                },
            }
        if self.extra_payload:
            payload.update(self.extra_payload())
        return payload

    def _trust_entries(self):
        """Trust entries for the sync (lock must be held)."""
        entries = [{"id": self.name, "secret": self._own_secret,
                    "status": "authorized", "ts": self._own_ts}]
        for pid, e in sorted(self.trust.items()):
            entries.append({"id": pid, "secret": e.get("secret"),
                            "status": e.get("status", "authorized"),
                            "ts": e.get("ts", 0.0)})
        return entries

    def _merge_trust(self, entries, sender=None):
        """Take over trust entries (latest-wins per ts; lock held).

        Deliberate sub-CA semantics: every authorized instance may
        propagate authorizations mesh-wide. To keep decisions traceable,
        every *new* foreign approval is logged.
        """
        if not isinstance(entries, list):
            return
        changed = False
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            pid = entry.get("id")
            secret = entry.get("secret")
            if not pid or pid == self.name or not isinstance(secret, str):
                continue
            try:
                ts = float(entry.get("ts") or 0.0)
            except (TypeError, ValueError):
                ts = 0.0
            cur = self.trust.get(pid)
            if cur is not None and float(cur.get("ts") or 0.0) >= ts:
                continue
            status = entry.get("status") or "authorized"
            if cur is None and status == "authorized":
                log.warning("mesh: new authorization of '%s' was propagated "
                            "by peer '%s' (sub-CA semantics: every "
                            "authorized instance can relay approvals)",
                            pid, sender or "–")
            elif cur is not None and cur.get("status") != status:
                log.info("mesh: trust status of '%s' changed '%s' → '%s' "
                         "(propagated by '%s')", pid, cur.get("status"),
                         status, sender or "–")
            self.trust[pid] = {"secret": secret, "status": status, "ts": ts}
            changed = True
        if changed:
            auth.save_trust(self.trust, self._store_dir)

    def _merge_mutes(self, raw, sender=None):
        """Take over mute entries (latest-wins per (instance, host)).

        Mutes are shared mesh state: any authorized instance may mute a
        host for another instance (documented under "Limits (honestly)";
        self-affecting changes are logged). Runs with the lock held
        (called from ``receive``); returns True when the entries for THIS
        instance changed (monitors need a resync).
        """
        if not isinstance(raw, dict):
            return False
        changed = False
        self_changed = False
        for pid, hosts in raw.items():
            if not isinstance(pid, str) or not pid \
                    or not isinstance(hosts, dict):
                continue
            if pid not in self.mutes and len(self.mutes) >= MAX_MUTE_PEERS:
                self._warn_cap("muted instances", MAX_MUTE_PEERS)
                continue
            entry = self.mutes.setdefault(pid, {})
            for h, val in hosts.items():
                if not isinstance(h, str) or not h:
                    continue
                if len(entry) >= MAX_MUTE_HOSTS and h not in entry:
                    self._warn_cap("muted hosts per instance",
                                   MAX_MUTE_HOSTS)
                    break
                if isinstance(val, dict):
                    ts, on = val.get("ts"), bool(val.get("on"))
                else:  # older numeric format: presence == muted
                    ts, on = val, True
                try:
                    ts = float(ts)
                except (TypeError, ValueError):
                    continue
                cur = entry.get(h, {}).get("ts")
                if cur is not None and cur >= ts:
                    continue
                was_on = entry.get(h, {}).get("on")
                entry[h] = {"ts": ts, "on": on}
                changed = True
                if pid == self.name and was_on != on:
                    self_changed = True
                    log.info("mesh: mute of host %s for this instance was "
                             "%s by peer '%s'", h,
                             "set" if on else "lifted", sender or "–")
        for pid in [p for p, e in self.mutes.items() if not e]:
            del self.mutes[pid]
            changed = True
        if changed:
            state.save_hosts({h: dict(m) for h, m in self.hosts.items()},
                             self.host_order, self.mutes)
        return self_changed

    def receive(self, payload, source_url=None, client_ip=None, push=False,
                expected_pid=None):
        """Process a peer payload (pull response or push).

        ``expected_pid``: the HMAC-authenticated identity of the sender. If
        ``payload["self"]`` deviates from it, the payload is discarded --
        this prevents any mesh member from injecting data under someone
        else's name.
        """
        if not isinstance(payload, dict):
            return
        pid = payload.get("self")
        if expected_pid and pid != expected_pid:
            log.warning("mesh: payload claims '%s', authenticated as "
                        "'%s' – discarded", pid, expected_pid)
            return
        url = source_url
        if not url and client_ip and payload.get("port"):
            url = f"http://{client_ip}:{payload['port']}"
        changed = self._merge_hosts(payload.get("hosts", {}))
        mutes_changed = False
        with self._lock:
            for peer in payload.get("peers", []):
                self._merge_peer_entry(peer)
            self._register_source(pid, url)
            entry = self.peers.get(pid)
            if entry is not None:
                now = time.time()
                entry["last_seen"] = now
                entry["last_contact"] = now
                if push:
                    # The peer sends us data itself: with an asymmetric
                    # firewall (only one direction open) our own requests
                    # go nowhere -- that is not an error.
                    entry["push_seen"] = now
            # Snapshots of the peer replace the old ones (per peer only
            # the latest state)
            if isinstance(payload.get("measurements"), dict):
                self._store_snapshot(self._peer_meas, pid,
                                     payload["measurements"])
                # Prune stale entries: hosts the peer no longer measures
                # (muted or removed there) must not linger in our view
                # as frozen old bars
                snap = self._peer_meas.get(pid)
                if snap:
                    measured = payload["measurements"]
                    for h in [k for k in snap if k not in measured]:
                        del snap[h]
            if isinstance(payload.get("links"), dict):
                self._store_snapshot(self._peer_links, pid,
                                     payload["links"])
            # Foreign snapshots this peer carries for us (relay)
            self._merge_relay(payload.get("relay"), pid)
            # Trust directory propagates authorizations mesh-wide
            self._merge_trust(payload.get("trust"), pid)
            # Shared mute state (may stop/start this instance's monitors)
            mutes_changed = self._merge_mutes(payload.get("mutes"),
                                              sender=pid)
        if mutes_changed:
            self._changed("mesh: mute state for this instance changed "
                          "(remote) – resyncing monitors")
        if changed:
            self._changed()

    @staticmethod
    def _cap_snapshot(snap):
        """Bound the snapshot: max keys, trim history to MAX_HISTORY."""
        if not isinstance(snap, dict):
            return {}
        out = {}
        for key, status in list(snap.items())[:MAX_SNAPSHOT_KEYS]:
            if not isinstance(status, dict):
                continue
            hist = status.get("history")
            if isinstance(hist, list) and len(hist) > MAX_HISTORY:
                status = dict(status)
                status["history"] = hist[-MAX_HISTORY:]
            out[key] = status
        return out

    def _store_snapshot(self, store, pid, snap):
        """Store the snapshot under pid (peer count bounded)."""
        if pid not in store and len(store) >= MAX_RELAY:
            self._warn_cap("relay-snapshots", MAX_RELAY)
            return
        store[pid] = self._cap_snapshot(snap)

    def _merge_relay(self, relay, sender):
        """Take over relay snapshots of foreign peers (lock must be held).

        Latest-wins per peer and host/link based on the newest history
        timestamp. Fresh relays are also a sign of life of the relayed
        peer: last_seen/last_contact are refreshed so relay peers are not
        wrongly pruned or shown as offline.
        """
        if not isinstance(relay, dict):
            return
        now = time.time()
        fresh_window = max(3 * self.interval, 30)
        for kind, store in (("measurements", self._peer_meas),
                            ("links", self._peer_links)):
            for pid, snap in list((relay.get(kind) or {}).items())[:MAX_RELAY * 4]:
                if pid in (self.name, sender) or not isinstance(snap, dict):
                    continue
                if pid not in store and len(store) >= MAX_RELAY:
                    self._warn_cap("relay-snapshots", MAX_RELAY)
                    continue
                cur = store.setdefault(pid, {})
                snap = self._cap_snapshot(snap)
                newest = 0.0
                for key, status in list(snap.items())[:MAX_SNAPSHOT_KEYS]:
                    if not isinstance(status, dict):
                        continue
                    if _latest_ts(status) >= _latest_ts(cur.get(key)):
                        cur[key] = status
                    newest = max(newest, _latest_ts(status))
                if newest and now - newest <= fresh_window:
                    entry = self.peers.get(pid)
                    if entry is not None:
                        entry["last_seen"] = max(entry["last_seen"], newest)
                        entry["last_contact"] = max(entry["last_contact"],
                                                    newest)

    def _auth_headers(self, url, body):
        """Signature headers for a request to url.

        Without a key (open join mode) the request carries only the Id --
        recipients treat that as a request ("join"), not as an
        authenticated identity.
        """
        headers = {"X-Fleetping-Id": self.name}
        key = self._sign_key(url)
        if key:
            headers.update(auth.sign(self.name, key, body))
        return headers

    def _pid_for_url(self, url):
        with self._lock:
            for pid, entry in self.peers.items():
                if url in entry["urls"]:
                    return pid
        return None

    def _sign_key(self, url):
        """Key for requests to url (see sign_key_for_pid)."""
        return self.sign_key_for_pid(self._pid_for_url(url))

    def sign_key_for_pid(self, pid):
        """Key for outgoing requests: own secret -- the recipient verifies
        with ``trust[us]``, which contains our secret (claim at approval).
        As long as the peer has not yet authorized us (join/adoption), the
        trust anchor signs.

        In open join mode (no anchor) we always sign with our own secret:
        before approval the recipient does not check the signature (it is a
        request), after approval it verifies the claim with it.
        """
        if not self._auth_enabled:
            return self._own_secret
        if pid:
            with self._lock:
                entry = self.trust.get(pid)
                if entry and entry.get("status") == "authorized":
                    return self._own_secret
        return self.trust_anchor

    def response_sign_key(self, via_anchor=False):
        """Key for sync responses.

        Normal case: the own secret – peers verify with ``trust[us]``.
        Adoption case (``via_anchor``: the request arrived with a valid
        anchor signature because the peer does not know our secret yet):
        the anchor – the joining peer verifies the response with the anchor
        it holds, so even the adoption sync is authenticated.
        """
        return self.trust_anchor if via_anchor else self._own_secret

    def _response_key(self, url):
        """Verification key for responses: the peer secret, else the anchor.

        Before adoption the peer's secret is unknown; such responses are
        then only acted on via their ``status`` field – never with data
        (see ``_verify_sync_response``).
        """
        pid = self._pid_for_url(url)
        with self._lock:
            entry = self.trust.get(pid) if pid else None
            if (entry and entry.get("status") == "authorized"
                    and entry.get("secret")):
                return entry["secret"]
        return None

    def _http_sync(self, url, method, body=None):
        """Sync request to url; returns (status, headers, body-bytes).

        With active TLS, only https with fingerprint check (before sending
        the data); otherwise plain HTTP via urllib. HTTP error statuses are
        not raised as exceptions but passed through. With ``--require-pin``
        an https URL without a pin is refused before contact.
        """
        headers = self._auth_headers(url, body or b"")
        if self._tls_context:
            pin = self.pin_for_url(url)
            if not pin and self._require_pin:
                raise tls.PinRequired(url)
            status, hdrs, rbody, fp = tls.pinned_request(
                url.rstrip("/") + SYNC_PATH, method=method, body=body,
                headers=headers, pin=pin, timeout=3)
            if not pin and fp:
                self._note_tofu_pin(url, fp)
            return status, hdrs, rbody
        request = urllib.request.Request(
            url.rstrip("/") + SYNC_PATH, data=body, method=method)
        request.add_header("Content-Type", "application/json")
        for hkey, hvalue in headers.items():
            request.add_header(hkey, hvalue)
        try:
            with urllib.request.urlopen(request, timeout=3) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def _warn_http(self, url, kind, detail=""):
        """Throttle error type per URL (like 'unreachable')."""
        now = time.time()
        last = self._warned_unreachable.get((url, kind), 0.0)
        if now - last >= UNREACHABLE_WARN_EVERY:
            self._warned_unreachable[(url, kind)] = now
            if kind == "pin-mismatch":
                log.error("mesh: certificate from %s does NOT match the pin – "
                          "%s; sync refused (man-in-the-middle suspicion "
                          "or certificate/anchor rotated?)", url, detail)
            else:
                log.warning("mesh: %s %s", url, detail)

    def _push(self, url):
        payload = self.sync_payload()
        key = self._sign_key(url)
        if not self._auth_enabled or key != self._own_secret:
            # Open join mode or join/adoption mode (anchor): include own
            # secret as a claim so approval is possible without a separate
            # exchange
            payload["claim"] = {"secret": self._own_secret}
        body = json.dumps(payload).encode("utf-8")
        had_pin = bool(self._tls_context and self.pin_for_url(url))
        try:
            status, headers, resp_body = self._http_sync(url, "POST", body)
        except tls.PinMismatch as exc:
            self._warn_http(url, "pin-mismatch",
                            f"expected {exc.expected}, got {exc.got}")
            return
        except tls.PinRequired:
            self._warn_pin_required(url)
            return
        except (urllib.error.URLError, OSError) as exc:
            log.debug("mesh: push to %s failed: %s", url, exc)
            return
        if status >= 400:
            self._warn_bad_response(url, status)
            self._handle_sync_error(url, resp_body)
            return
        try:
            resp = json.loads(resp_body)
        except ValueError:
            return
        self._dispatch_sync_response(url, headers, resp_body, resp,
                                     source_url=None, had_pin=had_pin)

    def _dispatch_sync_response(self, url, headers, raw_body, payload,
                                source_url, had_pin=False):
        """Verify a sync response and act on it (pull and push alike).

        Verification candidates, in order: the peer secret (once known and
        authorized), the trust anchor (adoption responses are signed with
        the anchor by the responder), then an TLS pin that already existed
        before this contact (the channel is authenticated by the pin).
        Unverified responses are acted on via their ``status`` field only –
        data in them is discarded (first-contact MITM protection).
        """
        kind, expected_pid = self._verify_sync_response(url, headers,
                                                        raw_body, payload,
                                                        had_pin=had_pin)
        if kind == "invalid":
            return
        if kind == "unverified":
            self._discard_unverified(url, payload)
            self._warned_unreachable.pop(url, None)
            return
        self._warned_unreachable.pop(url, None)
        self._handle_sync_response(url, payload, source_url=source_url,
                                   expected_pid=expected_pid)

    def _verify_sync_response(self, url, headers, raw_body, payload,
                              had_pin=False):
        """(kind, expected_pid) for a sync response.

        kind: ``verified`` (signature ok, data may be merged), ``invalid``
        (signature present but wrong – discard entirely), ``unverified``
        (no key available – status field only).

        ``had_pin``: a TLS pin existed before this contact – the channel
        is authenticated by the pin, so the payload (including the peer's
        secret claim) may be adopted. A pin adopted by TOFU during this
        very contact does not count.
        """
        key = self._response_key(url)
        if key:
            ok, resp_pid = auth.verify_sig(headers, key, raw_body)
            if not ok:
                log.warning("mesh: response from %s has no valid signature "
                            "– sync discarded", url)
                return "invalid", None
            return "verified", resp_pid
        if self._auth_enabled and self.trust_anchor:
            ok, _ = auth.verify_sig(headers, self.trust_anchor, raw_body)
            if ok:
                # Adoption response: the anchor authenticates the payload
                # (root of trust); the claimed pid is the responder's.
                pid = payload.get("self") \
                    if isinstance(payload, dict) else None
                return ("verified",
                        pid if isinstance(pid, str) and pid else None)
        if self._tls_context and had_pin:
            pid = payload.get("self") \
                if isinstance(payload, dict) else None
            return ("verified",
                    pid if isinstance(pid, str) and pid else None)
        return "unverified", None

    def _discard_unverified(self, url, payload):
        """First contact without a verification key: act on ``status`` only.

        Data in an unverified response (trust/hosts/relay/measurements) is
        discarded – a forged reply on the very first contact (MITM on the
        network path) could otherwise inject a trust directory.
        """
        if not isinstance(payload, dict):
            return
        extra = sorted(set(payload) - {"status"})
        if extra:
            log.warning("mesh: unverified response from %s carries data "
                        "(%s) – discarded (first contact without pin/secret; "
                        "MITM suspicion or peer bug)", url, ", ".join(extra))
        if payload.get("status") == "pending":
            now = time.time()
            last = self._waiting_noted.get(url, 0.0)
            if now - last >= 60:
                self._waiting_noted[url] = now
                log.info("mesh: %s is waiting for authorization by %s",
                         self.name, url)

    def _warn_pin_required(self, url):
        self._warn_http(url, "require-pin",
                        "refusing to contact without a pin (--require-pin); "
                        "pin via GUI ('Set pin') or --peer-pin host:port="
                        "sha256:...")

    def _pull(self, url):
        had_pin = bool(self._tls_context and self.pin_for_url(url))
        try:
            status, headers, body = self._http_sync(url, "GET")
        except tls.PinMismatch as exc:
            self._warn_http(url, "pin-mismatch",
                            f"expected {exc.expected}, got {exc.got}")
            return False
        except tls.PinRequired:
            self._warn_pin_required(url)
            return False
        except (urllib.error.URLError, OSError, ValueError) as exc:
            self._warn_unreachable(url, exc)
            return False
        if status >= 400:
            self._warn_bad_response(url, status)
            self._handle_sync_error(url, body)
            return False
        try:
            payload = json.loads(body)
        except ValueError:
            return False
        self._dispatch_sync_response(url, headers, body, payload,
                                     source_url=url, had_pin=had_pin)
        return True

    # -- TLS pins (out-of-band) ------------------------------------------------

    def pin_for_url(self, url):
        with self._lock:
            entry = self.pins.get(tls.pin_key(url))
            return entry.get("fingerprint") if entry else None

    def add_pin(self, target, fingerprint, name=None):
        return tls.add_pin(self.pins, target, fingerprint, name,
                           self._store_dir)

    def _note_tofu_pin(self, url, fp):
        """Adopt the observed fingerprint on first contact (TOFU).

        From the next run on the pin is verified; a later change is caught
        via the pin-mismatch path.
        """
        key = tls.pin_key(url)
        if (self.pins.get(key) or {}).get("fingerprint") == fp:
            return
        log.info("mesh: adopted TLS fingerprint of %s (TOFU, will be "
                 "verified from the next run on): %s", key, fp)
        self.add_pin(key, fp)

    def remove_pin(self, target):
        return tls.remove_pin(self.pins, target, self._store_dir)

    def _handle_sync_error(self, url, body):
        """Treat 403 responses (revoked/rejected/invalid) as a re-join."""
        try:
            data = json.loads(body) if isinstance(body, bytes) else body
        except (ValueError, OSError):
            return
        status = data.get("status") if isinstance(data, dict) else None
        if status in ("revoked", "rejected"):
            self._drop_trust(url, status)

    def _handle_sync_response(self, url, data, source_url=None,
                              expected_pid=None):
        """Evaluate the peer's status; sync when the payload is full."""
        if not isinstance(data, dict):
            return
        status = data.get("status")
        if status == "pending":
            now = time.time()
            last = self._waiting_noted.get(url, 0.0)
            if now - last >= 60:
                self._waiting_noted[url] = now
                log.info("mesh: %s is waiting for authorization by %s",
                         self.name, url)
            return
        if status in ("revoked", "rejected"):
            self._drop_trust(url, status)
            return
        if data.get("self"):
            self.receive(data, source_url=source_url or url,
                         expected_pid=expected_pid)

    def _drop_trust(self, url, status):
        """Drop trust in url so the peer submits a new request."""
        pid = self._pid_for_url(url)
        with self._lock:
            if pid and self.trust.pop(pid, None) is not None:
                auth.save_trust(self.trust, self._store_dir)
            log.warning("mesh: %s rejects us (%s) – dropped trust in %s, "
                        "will request again on the next run",
                        url, status, pid or url)

    def _warn_bad_response(self, url, code):
        """Name HTTP errors clearly (e.g. web port instead of engine port)."""
        now = time.time()
        last = self._warned_unreachable.get(url, 0.0)
        if now - last >= UNREACHABLE_WARN_EVERY:
            self._warned_unreachable[url] = now
            if code in (404, 405):
                log.warning("mesh: %s answers with HTTP %s on %s – "
                            "likely a web port was given instead of the "
                            "engine port: --peer must point to the engine "
                            "API port (--engine-port, default 8791)",
                            url, code, SYNC_PATH)
            else:
                log.warning("mesh: %s answers with HTTP %s on %s",
                            url, code, SYNC_PATH)

    def _warn_unreachable(self, url, exc):
        """Do not warn about the same thing every 5 s – minimum spacing per URL.

        If the peer sends us data regularly (push) but our requests fail,
        that is expected behavior with an asymmetric firewall (only one
        direction open) -- then INFO instead of WARNING.
        """
        now = time.time()
        last = self._warned_unreachable.get(url, 0.0)
        if now - last < UNREACHABLE_WARN_EVERY:
            return
        self._warned_unreachable[url] = now
        with self._lock:
            one_way = any(
                url in e["urls"] and e.get("push_seen", 0.0) > 0
                and now - e["push_seen"] <= max(3 * self.interval, 30)
                for e in self.peers.values()
            )
        if one_way:
            log.info("mesh: %s does not answer our own sync requests but "
                      "sends us data regularly – reachable one-way "
                      "(expected with an asymmetric firewall); sync runs via "
                      "the peer's push/pull", url)
        else:
            log.warning("mesh: peer at %s unreachable (%s)", url, exc)

    # -- status for the GUI -----------------------------------------------------------

    @property
    def tls_enabled(self):
        return bool(self._tls_context)

    def peer_ids(self):
        with self._lock:
            return sorted(self.peers)

    def peer_target(self, pid):
        """Host part of the first peer URL -- target for the link ping."""
        with self._lock:
            entry = self.peers.get(pid)
            if not entry or not entry["urls"]:
                return None
            url = sorted(entry["urls"])[0]
        return urlparse(url).hostname

    def peer_measurements(self):
        with self._lock:
            return {pid: dict(s) for pid, s in self._peer_meas.items()}

    def peer_links(self):
        with self._lock:
            return {pid: dict(s) for pid, s in self._peer_links.items()}

    def status(self):
        now = time.time()
        shared = self.shared_active_hosts()
        with self._lock:
            peers = [{"id": pid, "urls": sorted(e["urls"]),
                      "online": e["last_contact"] > 0
                      and now - e["last_contact"] <= max(3 * self.interval, 15),
                      "last_seen": e["last_seen"]}
                     for pid, e in self.peers.items()]
            removed = sorted(h for h, m in self.hosts.items()
                             if m["state"] != "active")
            # GUI only needs the active mutes (tombstones stay internal)
            mutes = {p: sorted(h for h, e in entries.items() if e.get("on"))
                     for p, entries in sorted(self.mutes.items())}
            mutes = {p: hs for p, hs in mutes.items() if hs}
        return {"self": self.name, "peers": peers,
                 "hosts": shared, "removed": removed,
                 "mutes": mutes,
                 "auth_mode": "anchor" if self._auth_enabled else "open-join",
                 "tls": bool(self._tls_context),
                 "fingerprint": self.tls_fingerprint,
                 "pins": [{"target": t, "fingerprint": e.get("fingerprint"),
                           "name": e.get("name")}
                          for t, e in sorted(self.pins.items())],
                 "pending": [{"id": pid, "since": e["since"],
                              "urls": sorted(e["urls"]),
                              "fingerprint": e.get("fingerprint")}
                             for pid, e in sorted(self.pending.items())],
                 "rejected": [{"id": pid, "since": e["since"]}
                              for pid, e in sorted(self.denied.items())],
                 "trust": [{"id": pid, "status": e.get("status", "authorized"),
                            "ts": e.get("ts")}
                           for pid, e in sorted(self.trust.items())]}
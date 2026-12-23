# fleetping

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)
![Dependencies](https://img.shields.io/badge/dependencies-stdlib%20only-success.svg)
![Self-hosted](https://img.shields.io/badge/self--hosted-yes-informational.svg)

Pings **any hosts/IPs from multiple locations at the same time** and shows all
measurements **time-synchronized for direct comparison** side by side: Was an
outage only on my end – or everywhere?

![fleetping web GUI: per-host timelines with green/red bars, one row per
measuring instance](docs/screenshot.gif)

## Quickstart

```bash
git clone https://github.com/jk-ai-labs/fleetping.git
cd fleetping
pipx install .            # or: pip install --user .
fleetping 192.168.1.1 8.8.8.8
# open http://127.0.0.1:8080 (login: admin; password: env
# FLEETPING_ADMIN_PASS, or generated and stored in ~/.config/fleetping/admin.json)
```

- **Multi-location:** multiple fleetping instances (PC, Raspberry Pi,
  Tailscale machine, …) ping the same hosts and share their measurements
  with each other automatically via mesh (push/pull, including via
  intermediate nodes).
- **Comparison at a glance:** one bar row per measuring instance per host,
  shared time window, **green** = response received, **red** = unreachable;
  tooltip with RTT, loss counters resettable with a click.
- **Encrypted communication:** engine port via TLS (self-signed,
  generated automatically), peers verified via fingerprint pinning, the
  sync is additionally HMAC-signed.
- **Easy to use:** Python stdlib only (no external dependencies),
  frontend without a JS framework, `pip install .` is enough – operation
  entirely via the web GUI in the browser.

## Invocation

```bash
# Combined (default): engine + web GUI in one process
fleetping 192.168.1.1 mixer.local

# Without hosts: the host list from the last invocation is used
fleetping

# Engine only (status API on 127.0.0.1:8791)
fleetping engine 192.168.1.1

# Web GUI only (connects to a running engine)
fleetping web
```

Run directly from the source directory without installation:

```bash
python3 -m fleetping 192.168.1.1
```

Install as the `fleetping` command:

```bash
pip install --user .        # or pipx install .
```

## Options

| Option | Default | Description |
|---|---|---|
| `HOST ...` | – | hosts to monitor (positional arguments) |
| `--interval` | `1.0` | ping interval in seconds |
| `--timeout` | `1` | ping timeout in seconds |
| `--engine-port` | `8791` | port of the engine API (combined/engine) |
| `--engine-bind` (alias `--bind`) | `127.0.0.1` | bind address of the engine API; use `0.0.0.0` or the respective IP for mesh peers on other machines |
| `--web-port` | `8080` | port of the web GUI (combined/web) |
| `--web-bind` | `127.0.0.1` | bind address of the web GUI |
| `--engine-url` (`web` only) | `http://127.0.0.1:8791` | base URL of the engine API |
| `--no-browser` | – | do not open a browser at start (combined) |
| `--trust-anchor` | – | trust anchor (root secret) for peer auth; better use env `FLEETPING_TRUST_ANCHOR` or `--trust-anchor-file` (the CLI value would otherwise end up in the process list) |
| `--trust-anchor-file` | – | file containing the trust anchor |
| `--admin-user` | `admin` | web GUI admin user (login) |
| `--admin-pass-file` | – | file containing the admin password (otherwise env `FLEETPING_ADMIN_PASS` or generated) |
| `--tls` | – | TLS on the engine port (default; only for backward compatibility) |
| `--no-tls` | – | disable TLS (plain-HTTP mesh, only on a trusted network) |
| `--tls-cert` / `--tls-key` | – | use an existing certificate instead of the generated one |
| `--peer-pin` | – | TLS fingerprint pin `host:port=sha256:…` (can be given multiple times, persistent; also in `web` mode) |
| `--require-pin` | – | refuse https peers without a pin on first contact (hardening opt-in; default bootstraps the pin via TOFU) |


## Web GUI

- **Add host**: input field at the top; new hosts are pinged immediately and
  persisted in the host list.
- **Remove host**: × button on the right in the host card.
- **Mute host per instance**: 🔇 button behind the instance name of a
  bar row – that instance stops pinging the host (e.g. because a
  firewall blocks ICMP from exactly this instance). Mute state is
  **shared mesh state** (latest-wins per instance+host, propagated in
  the sync payload): you can mute/unmute **any host/instance combination
  from any GUI**. The muted row stays visible (dimmed, no bars, 🔊 to
  unmute); the host stays in the shared list and other instances keep
  reporting. Persisted in `state.json` (`muted` map).
- **Reorder hosts**: grab the ⠿ handle on the left in the card header and
  drag the card to the desired position; the order is persistent per
  instance (own `state.json`).
- **Reset counters**: clicking "Lost: N" resets only that host counter;
  "Reset all counters" at the top resets all of them. The bar
  history (ring buffer, last 300 pings) is preserved.
- **Bar row strip**: one bar per ping, **time-synchronized across all
  hosts and instances**: a shared 5-minute window, each bar sits exactly
  at the position of its timestamp. One row per measuring instance per
  host (name on the left, color according to current state),
  minute markers with time labels on the last row. The scaling
  adapts to the window width – the entire time window is always
  visible, nothing is scrolled. Tooltip with timestamp and RTT.
- **Auto-merge for clean hosts**: if **no instance lost a ping** to a
  host within the visible 5-minute window, its individual bar rows
  collapse into a single merged "all OK (N)" row with a continuous
  green strip. Any loss forces the individual rows back. **Muted rows
  are never hidden by the merge** (they are controls, not data): the
  dimmed muted row with its 🔊 stays visible – on every GUI – as the
  unmute path, so the muted note always has a visible unmute button.
  Per host, the ⊞/⊟ toggle in the card header overrides the merge
  (preference is browser-local, `localStorage`).
- **Status dot** (next to the host name) shows the host's **mesh-wide
  state**, not whether this instance pings it – window-scoped (5 min),
  muted instances excluded: **green** = every measuring instance lost
  nothing (same condition as the merged "all OK" strip), **red** =
  every measuring instance lost something, **grey** = nobody measures
  (all muted / no data). Mixed cases: red if at least as many
  instances report losses as fine (ties go red – losses stay visible).
- **"Hosts" / "Mesh" tabs** (via click or URL anchor `#mesh`):
- **Mesh view**: full-mesh graph of the instances as a handcrafted SVG
  (no framework): nodes = instances (own one with a blue ring, offline
  instances grayed out), edges = directed instance pings, both directions
  as opposing arcs; color from green (0 % loss) to red (100 %). Clicking
  an edge opens the detail panel with the history of that connection;
  clicking a node highlights its connections (clicking empty space
  clears the highlight).
- **Clicking the instance name** of a row (or on a mesh edge):
  opens the detail panel with the history of exactly that connection. The
  detail panel is also shareable via deep link:
  `?detail=link:<src>→<dst>` or `?detail=host:<host>:<src>`.
- **Peer authorization** (mesh tab): pending requests with approve/
  reject, rejected peers with "Allow again", authorized peers with
  revoke (see "Security" section).
- **Login**: login page instead of a Basic Auth prompt; "Sign out" in the
  header ends the session.
- **TLS / fingerprint pinning** (mesh tab): own fingerprint to
  pin for peers, pin list with set/remove (see "Security"
  section).

## Persistence

The host list is stored in `~/.config/fleetping/state.json` (or
`$XDG_CONFIG_HOME/fleetping/state.json`, if set)
(hosts passed via the CLI or added/removed via the GUI). On the next
invocation without host arguments, these hosts are used again. Counters and
history are **not** persisted – they start at 0 on every invocation.

## Mesh: multiple instances share the host list

Multiple `fleetping` instances (e.g. on different machines in the LAN or
over Tailscale) form a peer pool:

```bash
# Instance 1 (reachable from other machines; does not actively dial any
# peer, but receives its push/pull – that is enough for full data exchange):
fleetping engine --name mixer --engine-bind 0.0.0.0 192.168.1.1

# Instance 2 – join via the engine API port of instance 1:
fleetping engine --name raspi --engine-bind 0.0.0.0 --peer http://mixer:8791
```

**Note**: `--peer` points at the **engine API port** (`--engine-port`,
default 8791) – **not** at the web port (default 8080). No mesh sync runs
over the web port; if `--peer` points there, the log explicitly reports
"responds with HTTP 404/405 – probably web port instead of engine port".

**Connections**: only the **URLs from `--peer`** are dialed (push + pull).
Further instances are learned via gossip or as push sources, but are not
dialed anymore – useful with firewalls that only allow one
direction, and in statically planned networks. Convergence is still
complete, because every sync payload contains the snapshots of other
peers **with relay**: whoever knows a peer directly also carries its
measurements for other instances. An instance without any `--peer`
is passive: it receives data only when contacted by others (the log
warns about this at startup).

**Bind address**: default is `127.0.0.1` (local only). To let mesh peers on
other machines sync, the engine must bind with `--engine-bind 0.0.0.0`
(or the respective IP/interface) – mind the firewall.

- **Host list = union** across all instances; adding/removing via
  GUI or CLI propagates into the pool (tombstone principle, latest-wins)
- **Sync** every `--sync-interval` seconds (push + pull to the `--peer`
  URLs); the peer list spreads via gossip – new pool members are
  learned and displayed automatically (and served via relay)
- **Measurement data is exchanged**: every instance publishes its
  host measurements (5-minute ring buffer) and additionally pings every peer –
  `GET /mesh/view` returns the merged view (measurements and links per
  source, directed instance-to-instance links)
- Peers without contact for > 10 min are discarded (gossip or relay reports
  count as contact); `--peer` URLs are kept permanently
- Internal API: `GET /mesh/state` (status for the GUI), `GET/POST /mesh/sync`
  (peer exchange); reachable via the web part as `/api/mesh/state`
- Identity: `--name` (default: hostname) – one instance per machine

Status: all milestones M1–M3 implemented (host-list sharing, measurement-/
link exchange, mesh GUI). Open ideas: peer tokens, discovery,
multi-home URLs.

> **Renaming pingtool → fleetping (12/2026):** The package is now called
> `fleetping` (`python3 -m fleetping …`). Existing configs under
> `~/.config/pingtool/` were migrated once, automatically, to
> `~/.config/fleetping/` during the update (existing data is preserved).
> After the update, all instances of the mesh must be on the new version
> (header/cookie names have changed) and re-authorize once; environment
> variables are now `FLEETPING_ADMIN_PASS` / `FLEETPING_TRUST_ANCHOR`.

## Security: peer authorization and web login

### Trust anchor (root secret, optional)

The **trust anchor** is a shared root secret that is set identically on all
instances that should trust each other: `--trust-anchor SECRET`,
env `FLEETPING_TRUST_ANCHOR` or `--trust-anchor-file PATH`. It is
**optional**. The anchor is a shared secret **and the authorization
itself**: with an anchor configured, a request carrying a valid anchor
signature is authorized immediately – **no manual approval needed**.
Afterwards the traffic runs HMAC-verified on the instance secrets.

**With anchor: automatic authorization.** Anyone who can produce a valid
anchor signature joins without a GUI gate; the secret takeover happens
via the trust directory in the (anchor-verified) exchange, and one-way
meshes (only the joining side dials) converge without any approval.
A **revoke/reject overrides the anchor**: a locally revoked or denied
peer is refused even with a valid anchor signature (kill switch);
"Allow again" in the GUI lifts it.

**Without anchor: open join mode.** Anyone who can reach the engine port
can submit a request (instance name + IP appear in the GUI under "Peer
authorization"), but receives **no data** – no
payload, only `{"status":"pending"}` – until the admin has approved the
request in the GUI. The approval is the human gate; afterwards the
traffic runs HMAC-verified with the instance secrets (the request carries the
own secret as a claim, the response returns the own secret).

**Migration without/before an anchor:** After updating to this version,
existing open peers re-register once as a request → click "Authorize"
in the GUI once → then continue unchanged.

### Instance secrets and HMAC

Every instance generates its own secret on first start
(`secrets.token_urlsafe(24)`, persisted in `~/.config/fleetping/instance.json`,
chmod 600). Every sync request/response carries the headers
`X-Fleetping-Id`, `X-Fleetping-Ts`, `X-Fleetping-Sig`; the sig is
`HMAC-SHA256(key, "<name>:<ts>:<sha256(body)>")` (replay window ±120 s).
Key: the own secret (the receiver verifies with its
`trust[sender]` entry) or the anchor in join mode.

### Approval flow (GUI in the mesh tab, "Peer authorization" section)

Open-join mode (no anchor) – the GUI gate:

1. Peer starts with `--peer …` and submits a **request** (its secret as
   a claim, plus TLS fingerprint) – the receiver keeps it as **pending**.
2. Admin **approves** or **rejects** (rejection is sticky until
   "Allow again").
3. The peer's next sync runs through the adoption stage: it still signs
   with the anchor (or, without anchor, unverified), receives the full
   payload (incl. trust directory with the receiver's secret) and adopts
   the secret from the following sync on.
4. **Propagation**: authorizations travel mesh-wide in the trust directory of
   every sync payload (latest-wins by timestamp) – an approval
   on one instance applies to the whole pool; secrets are
   exchanged between authorized instances in the process.
5. **Revocation** (GUI): the peer is rejected, drops its trust and
   submits a new request on the next run.

Anchor mode – no GUI gate: requests with a valid anchor signature are
authorized on arrival (log line "anchor-authorized peer …"); the GUI
section only serves for revocation and for lifting a revoke ("Allow
again").

Non-mesh endpoints of the engine API (`/status`, `/hosts`, `/reset`,
`/mesh/state|view`, approve/reject/revoke) are only reachable from
**localhost** or with valid admin credentials; the web proxy sits on
localhost and therefore works without issues.

### Web login (login page + session cookie)

The web GUI (all routes incl. `/api/*`) is protected by a **login page**
(`/login`): after successful sign-in a session cookie is
set (`fleetping_session`, HttpOnly, SameSite=Lax; **Secure** when
behind a TLS proxy via `X-Forwarded-Proto: https`). Unauthenticated
requests are redirected to `/login` (API calls get 401, the GUI
switches over on its own). The header link "Sign out" (`/logout`) ends the
session. Sessions live only in memory (12 h sliding; server restart =
sign-out).

Password sources (in priority order): env `FLEETPING_ADMIN_PASS` →
`--admin-pass-file` → otherwise generated on first start and persisted in
`admin.json` (chmod 600) so restarts keep the password; the value
is stored in that file (not in the log). User: `--admin-user` (default `admin`).

**Direct engine API access** from other machines (not via the web
proxy) still uses Basic Auth with the same credentials – the
engine API is otherwise only open on localhost.

**Traefik/TLS**: TLS will be terminated later via a Traefik proxy; the
login page and the session cookie are prepared for it (`Secure` flag
automatically behind a TLS proxy), nothing needs to be changed in the code.

### TLS on the engine port (default, automatic pinning)

TLS is **active by default**: on first start a self-signed
certificate is generated via `openssl` (`~/.config/fleetping/tls/`, key chmod
0600, valid for 10 years); the SHA256 fingerprint is shown in the log and in
the GUI (mesh tab, **TLS / fingerprint pinning**). Disabling only with
`--no-tls` (plain-HTTP mesh, only on a trusted network).

**Pinning happens automatically**, out-of-band copying is not needed:

- The join request carries the TLS fingerprint of the requesting instance
  in its payload; the GUI shows it in the pending row (name, IP,
  fingerprint) for visual inspection.
- **Approval pins automatically**: upon authorization,
  `host:port → fingerprint` is recorded in `pins.json`.
- **First contact on both sides (TOFU bootstrap):** when an instance
  dials an https:// URL without a pin, it adopts the fingerprint it saw and
  verifies it from the next run on. The first contact is thus
  TOFU-vulnerable – the human gate before it (approval with name + IP +
  fingerprint) remains.
- From the second contact on, the pin is verified **before sending any
  data**: mismatch → connection discarded + ERROR (suspected MITM or
  rotated certificate → then deliberately re-pin, via GUI or
  `--peer-pin host:port=sha256:…`; manual pins take precedence).
- **Response verification order** (sync responses, pull and push): peer
  secret → trust anchor (adoption) → TLS pin that existed before the
  contact. Without any of these (first contact in open-join mode) only the
  `status` field is acted on – data is discarded with a warning. See
  „Limits (honestly)" for the residual TOFU window and `--require-pin`.

- TLS provides **confidentiality** (host list, measurements, trust
  directory are no longer in cleartext on the network); the HMAC auth
  remains in addition.
- The mesh runs **only** over TLS or only over plain HTTP – mixed
  operation is not possible; `--peer` URLs use `https://`.
- With TLS active, the web GUI automatically proxies to `https://` (local
  certificate, without CA verification – authenticity comes from the pin on
  the engine). In separate `web` mode, `--engine-url` also accepts
  `https://…` and requires a pin for remote engines.
- Bring your own certificate: `--tls-cert` + `--tls-key` (e.g. from an
  internal CA/ACME); the pinning remains unchanged.

### Bind protection and identity (security review 12/2026)

- **Without a trust anchor**, the **open join mode** runs: anyone at the
  engine port can submit a request (name + IP appear in the GUI under
  "Peer authorization"), but receives **no data** until the admin
  approves the request. Startup is not refused, but it is logged
  prominently. **With a trust anchor**, the anchor signature *is* the
  approval: peers join automatically (no GUI gate); a revoke/reject
  overrides the anchor (kill switch, "Allow again" lifts it).
- **Identity binding**: the header ID authenticated via HMAC is
  binding; a payload claiming to be another name is
  discarded (always for the POST path, for the pull path when the response
  signature is verified).
- **Sub-CA semantics of trust propagation** (a deliberate decision):
  every authorized instance can pass approvals on mesh-wide.
  Every *new* third-party approval is logged as WARN so the decision
  remains traceable. Anyone who wants to approve only one instance can
  choose its `--peer` URLs accordingly.
- **Robustness against malicious payloads**: hostnames from the mesh are
  validated as via GUI/CLI (no leading `-`, so nothing passes through as a
  ping option; `ping` additionally receives `--` before the host),
  timestamp types are checked, and all structures derived from payloads
  are bounded (hosts 500, peers 50, requests/rejections 50 each,
  relay snapshots 50, history 300 – excesses are discarded and
  warned about once). Request bodies are limited to 2 MB (413 on
  exceedance, invalid Content-Length → 400).
- **Web proxy to foreign engines**: `fleetping web` with an `https://`
  engine URL outside localhost requires a pin
  (`--peer-pin host:port=sha256:…`); mismatch → 502 with a clear
  message. The proxy identifies itself to the engine with its
  admin credentials (Basic Auth) – the same ones as for the GUI.

### Limits (honestly)

- Whoever holds the **anchor** *is* the trust circle: in anchor mode the
  anchor signature is the approval, so an anchor holder joins
  immediately and can also sync under any name. An anchor leak = root
  compromise → rotate the anchor and revoke the affected instances
  (revocations survive the rotation and override the new anchor until
  lifted).
- **First contact is unverified by design and carries no data:** a sync
  response is merged only when it verifies via the peer secret, the trust
  anchor (adoption responses are signed with the anchor) or a TLS pin that
  already existed before the contact. Without one of these (first contact,
  open-join mode, no pin yet) only the `status` field is acted on; data in
  such a response is discarded with a warning (MITM protection). Consequence
  for the TOFU bootstrap: an attacker winning the *first* contact gets no
  data but can pin their own certificate via TOFU – the following contact
  would then trust them. Mitigations: `--require-pin` (refuses unpinned
  https peers before contact), Tailscale/LAN, and the approval screen
  showing name + IP + fingerprint.
- The **adoption response** (first payload after approval) is signed with
  the trust anchor in anchor mode, so the joining peer verifies it with the
  anchor it holds. In open-join mode (no anchor) adoption relies on the
  pinned TLS channel (see above).
- **Mute is a trust-circle action:** any authorized instance can mute a
  host for another instance (shared state, latest-wins) – a compromised
  or buggy member could blind parts of the monitoring. Every self-
  affecting mute change is logged as INFO ("set/lifted by peer …") so it
  stays traceable; revoke the instance if needed.
- Replay within the ±120 s window is theoretically possible (sync payloads
  are idempotent); a nonce cache would be a later extension.
- Persisted secrets (`instance.json`, `trust.json`) are stored in cleartext
  under `~/.config/fleetping/` (0600) – filesystem access = compromise.

## Logging / debugging

Stdlib `logging`, no dependencies. Flags (all modes):

| Flag | Default | Description |
|---|---|---|
| `--log-level` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `--log-file` | stderr | log file (`-` = stderr) |

Format: `2026-12-20 15:53:19 INFO [fleetping.mesh] mesh: learned peer alpha (…)`.

Logged events:

- `INFO`: start/stop, add/remove host (locally and via mesh),
  monitor start/stop, peer first contact and gossip learning, host reachability changes
- `WARNING`: instance without any `--peer` (**passive** – dials no one,
  only receives active contact), peer unreachable (throttled to 1×/min),
  host without a response
- `DEBUG`: sync errors in detail, HTTP requests, state saving

**Debug checklist "Instance does not appear in the mesh view":**

1. Read the instance's log: does it say `ping self-test … failed`? Then
   the ping invocation does not work on this system (platform differences
   in ping flags, e.g. macOS vs. Linux); use `--log-level DEBUG` to see the
   concrete command together with its output in the log.
2. Does it say `has no --peer URLs configured`? Then the instance is
   passive: it receives data only when other instances contact it.
   With `--peer <url>` it starts actively (and dials that peer regularly);
   conversely, it is also sufficient if a **different** instance
   has `--peer <its-url>` set – then the data exchange flows in
   both directions via their push/pull.
3. Are there `Peer … unreachable` warnings? Then check URL/firewall
   (is the engine port reachable? Note: `--peer` points at the engine port,
   not at the web port). If the firewall is **asymmetric** – the peer
   sends us data but does not respond to our requests – an INFO message
   "reachable one-way" appears instead: this is expected behavior when only
   one direction is open, not an error; the sync
   runs via the peer's push/pull.
4. Is there nothing in the log at all? Then the process is not running at all, or on a
   different port (`ss -tlnp | grep <port>`).
5. In the mesh tab, the web GUI additionally shows a hint when the instance
   does not know any peers yet.

## Internal API (engine, localhost only)

| Method | Path | Purpose |
|---|---|---|
| GET | `/status` | JSON: hosts, history, counters |
| POST | `/hosts` | add host (`{"host": "..."}`) |
| DELETE | `/hosts/<name>` | remove host |
| POST | `/hosts/order` | set host order (`{"order": [...]}`) |
| POST | `/hosts/mute` | mute a host for an instance (`{"host": "...", "peer": "..."}`; `peer` defaults to self) |
| DELETE | `/hosts/mute` | unmute (same body) |
| POST | `/reset` | reset counters (`{"host": "..."}` or empty = all) |
| GET | `/mesh/state` | mesh status: instance, peers, host list |
| GET | `/mesh/view` | merged view: measurements/links per source |
| GET | `/mesh/sync` | sync payload for peers (peer-authenticated) |
| POST | `/mesh/sync` | receive a peer's sync payload (push, peer-authenticated) |
| POST | `/mesh/approve` | authorize peer (`{"id": …}`; also works for rejected peers) |
| POST | `/mesh/reject` | reject peer (sticky until "Allow again") |
| POST | `/mesh/revoke` | revoke trust in peer (peer re-registers) |
| POST | `/mesh/pin` | set TLS fingerprint pin (`{"target": "host:port", "fingerprint": "sha256:…"}`) |
| DELETE | `/mesh/pin` | remove pin (`{"target": "host:port"}`) |

The web part proxies `/api/*` to these endpoints, the browser only sees the
web port.

## Daemon perspective (later)

Engine and web are separate commands and can e.g. run as two systemd
user services:

```ini
# ~/.config/systemd/user/fleetping-engine.service
[Unit]
Description=fleetping engine

[Service]
ExecStart=%h/.local/bin/fleetping engine 192.168.1.1
Restart=on-failure

[Install]
WantedBy=default.target
```

Analogously `fleetping-web.service` with `ExecStart=%h/.local/bin/fleetping web`.

"use strict";

const hostsEl = document.getElementById("hosts");
const meshGraphEl = document.getElementById("mesh-graph");
const hostsViewEl = document.getElementById("hosts-view");
const meshViewEl = document.getElementById("mesh-view");
const errorEl = document.getElementById("error");
const addForm = document.getElementById("add-form");
const addInput = document.getElementById("add-input");
const resetAllBtn = document.getElementById("reset-all");
const emptyHint = document.getElementById("empty-hint");
const detailEl = document.getElementById("detail");
const detailTitle = document.getElementById("detail-title");
const detailStats = document.getElementById("detail-stats");
const detailStripEl = document.getElementById("detail-strip");
const detailClose = document.getElementById("detail-close");
const tabHosts = document.getElementById("tab-hosts");
const tabMesh = document.getElementById("tab-mesh");
const meshHintEl = document.getElementById("mesh-hint");

// Time axis: all hosts share a common time window and the same
// scale – the same point in time therefore lies at the same X position.
// The scaling adapts responsively to the container width: the entire
// window is always visible, it does not scroll (no scrollbar).
const WINDOW_SECONDS = 300; // displayed time range: 5 minutes
const BAR_WIDTH = 3;        // max. bar width in px
const TICK_SECONDS = 60;    // time marks/labels every 60 s
const TICK_LABEL_WIDTH = 50;// width of a time label in px

const SVG_NS = "http://www.w3.org/2000/svg";
const ARROW = "\u2192";
const EMPTY_STATUS = { history: [], sent: 0, lost: 0, loss_pct: 0,
                       last_ok: false, last_rtt: null };

const cards = new Map();   // host -> card DOM + strip state
let lastData = null;
let dragHost = null;       // host whose card is currently being dragged
let detailSel = null;      // {kind:"host",host,src} | {kind:"link",key}
let detailStrip = null;    // strip state of the detail panel
let detailAxis = null;     // time axis of the detail panel
let meshEls = null;        // {sig, svg, nodes, edges, focus}

function fmtTime(ts) {
  return new Date(ts * 1000).toLocaleTimeString();
}

function showError(message) {
  errorEl.textContent = message;
  errorEl.classList.remove("hidden");
}

function clearError() {
  errorEl.textContent = "";
  errorEl.classList.add("hidden");
}

async function api(method, path, body) {
  const options = { method, headers: { "Content-Type": "application/json" } };
  if (body !== undefined) options.body = JSON.stringify(body);
  const response = await fetch(path, options);
  if (response.status === 401) {
    // Session expired/logged out -> login page (server redirects there)
    window.location.replace("/login");
    throw new Error("Login required");
  }
  if (!response.ok) {
    let message = `HTTP ${response.status}`;
    try {
      const data = await response.json();
      if (data.error) message = data.error;
    } catch { /* Response without a JSON body */ }
    throw new Error(message);
  }
  return response.json();
}

// -- Bar strip ---------------------------------------------------------------

function makeStrip() {
  const strip = document.createElement("div");
  strip.className = "strip";
  // The inner container persists – only bars/markers are
  // added/removed/moved, so nothing flickers.
  const inner = document.createElement("div");
  inner.className = "strip-inner";
  strip.appendChild(inner);
  return { strip, inner, bars: [], ticks: new Map(), lastT: 0 };
}

// Time axis (minute labels) below a bar stack; created once per card
// like the strips and only updated afterwards.
function makeAxis() {
  const el = document.createElement("div");
  el.className = "strip-axis";
  return { el, ticks: new Map() };
}

function renderAxis(axis, windowEnd) {
  if (!axis) return;
  const windowStart = windowEnd - WINDOW_SECONDS;
  const innerWidth = axis.el.clientWidth;
  if (!innerWidth) return; // e.g. hidden – retry on the next tick
  const pxPerSec = innerWidth / WINDOW_SECONDS;
  for (const [t, el] of axis.ticks) {
    if (t < windowStart) {
      el.remove();
      axis.ticks.delete(t);
    }
  }
  const firstTick = Math.ceil(windowStart / TICK_SECONDS) * TICK_SECONDS;
  for (let t = firstTick; t <= windowEnd; t += TICK_SECONDS) {
    const x = (t - windowStart) * pxPerSec;
    let el = axis.ticks.get(t);
    if (!el) {
      el = document.createElement("div");
      el.className = "axis-tick";
      el.textContent = new Date(t * 1000).toLocaleTimeString();
      axis.el.appendChild(el);
      axis.ticks.set(t, el);
    }
    el.style.left = `${x}px`;
    // Hide the label if it would extend past the right edge
    el.style.display = x > innerWidth - TICK_LABEL_WIDTH ? "none" : "";
  }
}

function renderStrip(card, host, windowEnd) {
  const windowStart = windowEnd - WINDOW_SECONDS;
  const strip = card.strip;
  const inner = card.inner;

  // Responsive scale: the whole time window fits into the container width
  const innerWidth = strip.clientWidth;
  if (!innerWidth) return; // e.g. hidden – retry on the next tick
  const pxPerSec = innerWidth / WINDOW_SECONDS;
  const barWidth = Math.max(1, Math.min(BAR_WIDTH, pxPerSec * 0.7));
  inner.style.width = `${innerWidth}px`;

  // Engine restart detected (history went backwards)? Rebuild then.
  const history = host.history || [];
  const last = history.length ? history[history.length - 1].t : 0;
  if (last < card.lastT) {
    for (const b of card.bars) b.el.remove();
    card.bars = [];
    card.lastT = 0;
  }

  // Minute gridlines: remove old ones, add missing ones, shift positions
  for (const [t, el] of card.ticks) {
    if (t < windowStart) {
      el.remove();
      card.ticks.delete(t);
    }
  }
  const firstTick = Math.ceil(windowStart / TICK_SECONDS) * TICK_SECONDS;
  for (let t = firstTick; t <= windowEnd; t += TICK_SECONDS) {
    let el = card.ticks.get(t);
    if (!el) {
      el = document.createElement("div");
      el.className = "gridline-mark";
      const line = document.createElement("div");
      line.className = "gridline";
      el.appendChild(line);
      inner.appendChild(el);
      card.ticks.set(t, el);
    }
    el.style.left = `${(t - windowStart) * pxPerSec}px`;
  }

  // Bars: only add and clean up – no full rebuild
  while (card.bars.length && card.bars[0].t < windowStart) {
    card.bars.shift().el.remove();
  }
  for (const entry of history) {
    if (entry.t <= card.lastT) continue;
    card.lastT = entry.t;
    if (entry.t < windowStart) continue;
    const bar = document.createElement("div");
    bar.className = `bar ${entry.ok ? "ok" : "bad"}`;
    bar.title = entry.ok
      ? `${fmtTime(entry.t)} – ${entry.rtt.toFixed(1)} ms`
      : `${fmtTime(entry.t)} – no response`;
    inner.appendChild(bar);
    card.bars.push({ t: entry.t, el: bar });
  }
  // Update positions (and widths) of all bars: the window keeps moving,
  // same point in time -> same X position for all hosts.
  for (const b of card.bars) {
    b.el.style.left = `${(b.t - windowStart) * pxPerSec}px`;
    b.el.style.width = `${barWidth}px`;
  }
}

// -- Host cards --------------------------------------------------------------

function buildCard(name) {
  const root = document.createElement("section");
  root.className = "card";
  root.dataset.name = name;

  const head = document.createElement("div");
  head.className = "card-head";

  const dot = document.createElement("span");
  dot.className = "dot";

  const title = document.createElement("h2");
  title.textContent = name;

  // Grip for reordering: drag & drop only active while grabbing the grip
  const grip = document.createElement("span");
  grip.className = "grip";
  grip.textContent = "⠿";
  grip.title = "Drag to reorder (order is saved)";
  grip.addEventListener("mousedown", () => { root.draggable = true; });
  grip.addEventListener("mouseup", () => { root.draggable = false; });
  root.addEventListener("dragstart", (ev) => {
    dragHost = name;
    root.classList.add("dragging");
    ev.dataTransfer.effectAllowed = "move";
    ev.dataTransfer.setData("text/plain", name);
  });
  root.addEventListener("dragend", () => {
    dragHost = null;
    root.classList.remove("dragging");
    root.draggable = false;
    for (const c of cards.values()) {
      c.root.classList.remove("drop-before", "drop-after");
    }
  });
  root.addEventListener("dragover", (ev) => {
    if (!dragHost || dragHost === name) return;
    ev.preventDefault();
    ev.dataTransfer.dropEffect = "move";
    const rect = root.getBoundingClientRect();
    const before = ev.clientY < rect.top + rect.height / 2;
    root.classList.toggle("drop-before", before);
    root.classList.toggle("drop-after", !before);
  });
  root.addEventListener("dragleave", () => {
    root.classList.remove("drop-before", "drop-after");
  });
  root.addEventListener("drop", async (ev) => {
    ev.preventDefault();
    if (!dragHost || dragHost === name) return;
    const rect = root.getBoundingClientRect();
    const before = ev.clientY < rect.top + rect.height / 2;
    root.classList.remove("drop-before", "drop-after");
    const order = lastData && Array.isArray(lastData.hosts)
      ? [...lastData.hosts] : [];
    const from = order.indexOf(dragHost);
    if (from >= 0) order.splice(from, 1);
    const at = order.indexOf(name);
    order.splice(before ? at : at + 1, 0, dragHost);
    try {
      await api("POST", "/api/hosts/order", { order });
      clearError();
      refresh();
    } catch (err) {
      showError(`Reorder failed: ${err.message}`);
    }
  });

  const removeBtn = document.createElement("button");
  removeBtn.className = "remove";
  removeBtn.type = "button";
  removeBtn.textContent = "×";
  removeBtn.title = "Remove host";
  removeBtn.addEventListener("click", async () => {
    try {
      await api("DELETE", `/api/hosts/${encodeURIComponent(name)}`);
      clearError();
      refresh();
    } catch (err) {
      showError(`Could not remove host "${name}": ${err.message}`);
    }
  });

  // Collapse toggle (only shown while the host is clean – no losses in
  // the window from any instance): ⊞ show individual bars, ⊟ merge
  const collapseBtn = document.createElement("button");
  collapseBtn.className = "collapse-toggle";
  collapseBtn.type = "button";
  collapseBtn.style.display = "none";
  collapseBtn.addEventListener("click", () => {
    const key = expandedKey(name);
    if (localStorage.getItem(key)) localStorage.removeItem(key);
    else localStorage.setItem(key, "1");
    clearError();
    refresh();
  });

  head.append(grip, dot, title, collapseBtn, removeBtn);

  const stats = document.createElement("div");
  stats.className = "stats";

  // One bar row per instance (measurement source); rows are
  // added/removed as needed (see ensureRow/renderHosts). Below them the
  // shared time axis (minute labels).
  const rowsEl = document.createElement("div");
  rowsEl.className = "strip-rows";
  const axis = makeAxis();

  // Merged "all OK" row for clean hosts (no losses in the window from
  // any instance): replaces the individual rows until the user expands
  // them again via the ⊞/⊟ toggle (preference per host, localStorage)
  const mergedEl = document.createElement("div");
  mergedEl.className = "strip-row merged-row";
  mergedEl.style.display = "none";
  const mergedLabel = document.createElement("button");
  mergedLabel.type = "button";
  mergedLabel.className = "strip-label ok";
  mergedLabel.addEventListener("click", () => {
    if (card.mergedSrc) {
      openDetail({ kind: "host", host: name, src: card.mergedSrc });
    }
  });
  const mergedStrip = document.createElement("div");
  mergedStrip.className = "strip";
  const mergedOk = document.createElement("div");
  mergedOk.className = "strip-ok";
  mergedStrip.appendChild(mergedOk);
  mergedEl.append(mergedLabel, mergedStrip);
  rowsEl.insertBefore(mergedEl, rowsEl.firstChild);

  root.append(head, stats, rowsEl, axis.el);
  hostsEl.appendChild(root);
  return { root, dot, stats, rowsEl, rowStates: new Map(), axis,
           mergedEl, mergedLabel, mergedOk, mergedSrc: null,
           collapseBtn };
}

// Ensure a row (name on the left + bars on the right) for a measurement
// source. The row persists – only label/bars are updated, so nothing
// flickers while polling.
function ensureRow(card, src, host) {
  let row = card.rowStates.get(src);
  if (!row) {
    const rowEl = document.createElement("div");
    rowEl.className = "strip-row";
    const label = document.createElement("button");
    label.type = "button";
    label.className = "strip-label";
    label.addEventListener("click", () =>
      openDetail({ kind: "host", host, src }));
    // Mute toggle behind the instance name: mutes/unmute THIS host for
    // THIS instance – shared mesh state, works from any GUI
    const mute = document.createElement("button");
    mute.type = "button";
    mute.className = "row-mute";
    mute.textContent = "🔇";
    mute.addEventListener("click", async () => {
      const unmute = mute.classList.contains("active");
      try {
        await api(unmute ? "DELETE" : "POST", "/api/hosts/mute",
                  { host, peer: src });
        clearError();
        refresh();
      } catch (err) {
        showError(`${unmute ? "Unmute" : "Mute"} failed: ${err.message}`);
      }
    });
    const stripState = makeStrip();
    rowEl.append(label, mute, stripState.strip);
    card.rowsEl.appendChild(rowEl);
    row = { rowEl, label, mute, ...stripState };
    card.rowStates.set(src, row);
  }
  return row;
}

function getCard(name) {
  if (!cards.has(name)) cards.set(name, buildCard(name));
  return cards.get(name);
}

function statusText(st) {
  return st && st.last_ok && st.last_rtt !== null
    ? `${st.last_rtt.toFixed(1)} ms` : "DOWN";
}

function clearStrip(row) {
  // Remove all bars/gridline marks (muted rows show no bars)
  for (const b of row.bars) b.el.remove();
  for (const el of row.ticks.values()) el.remove();
  row.bars = [];
  row.ticks.clear();
  row.lastT = 0;
}

// Per-host preference "show individual bars even when clean"
// (browser-local; the merged view is the default for clean hosts)
function expandedKey(host) {
  return "fleetping.expanded." + host;
}

// Card dot color from the per-source window counts (muted sources
// excluded by the caller): green = every measuring source fine,
// red = every measuring source lost, gray = nobody measures
// (all muted / no data), half-green/half-red = both states present.
function dotState(okSrcs, badSrcs) {
  if (!okSrcs && !badSrcs) return "muted";
  if (!badSrcs) return "ok";
  if (!okSrcs) return "bad";
  return "mixed";
}

// [entries, losses] of one source inside the visible window
function windowCounts(status, windowStart) {
  let entries = 0;
  let losses = 0;
  for (const e of (status && status.history) || []) {
    if (e.t >= windowStart) {
      entries++;
      if (!e.ok) losses++;
    }
  }
  return [entries, losses];
}

function renderHosts(data, windowEnd) {
  const seen = new Set();
  // Shared mute state: instance -> [hosts] (mesh-wide, latest-wins)
  const mutedFor = {};
  for (const [pid, hosts] of Object.entries(data.mutes || {})) {
    mutedFor[pid] = new Set(hosts);
  }
  const isMuted = (src, host) => (mutedFor[src] || new Set()).has(host);

  // data.hosts is the shared active list – stable order, cards never
  // jump around when something gets muted
  for (const host of data.hosts) {
    seen.add(host);
    const sources = data.measurements[host] || {};
    const local = sources[data.self] || EMPTY_STATUS;
    const selfMuted = isMuted(data.self, host);
    const card = getCard(host);
    // Enforce canonical order (moves existing cards) so the
    // persisted sorting also holds after polls
    hostsEl.appendChild(card.root);

    // Card dot = the host's mesh-wide state, not "do I ping it"
    // (see dotState for the color rules)
    const dotStart = windowEnd - WINDOW_SECONDS;
    let okSrcs = 0;
    let badSrcs = 0;
    for (const [src, st] of Object.entries(sources)) {
      if (isMuted(src, host)) continue;
      const [entries, losses] = windowCounts(st, dotStart);
      if (!entries) continue; // neutral: not measuring in this window
      if (losses) badSrcs++;
      else okSrcs++;
    }
    const ds = dotState(okSrcs, badSrcs);
    card.dot.className = `dot ${ds}`;
    card.dot.title = ds === "muted"
      ? "No instance is measuring this host (all muted or no data)"
      : `${okSrcs} without losses, ${badSrcs} with losses `
        + "(5-min window, muted excluded)";

    if (selfMuted) {
      // Stats row: no local counters (no monitor here) – explain instead
      card.stats.textContent = "";
      const note = document.createElement("span");
      note.className = "muted-note";
      note.textContent = "Ping muted on this instance"
        + " – unmute via 🔊 (⊞ if the rows are merged).";
      card.stats.appendChild(note);
    } else {
      // Stats row (counters of this host, local reset on click)
      card.stats.textContent = "";
      const sent = document.createElement("span");
      sent.textContent = `Sent: ${local.sent}`;
      const lost = document.createElement("button");
      lost.className = "stat lost";
      lost.type = "button";
      lost.title = "Click: reset the counters of this host";
      lost.textContent = `Lost: ${local.lost}`;
      lost.addEventListener("click", async () => {
        try {
          await api("POST", "/api/reset", { host });
          clearError();
          refresh();
        } catch (err) {
          showError(`Reset failed: ${err.message}`);
        }
      });
      const loss = document.createElement("span");
      loss.textContent = `Loss: ${local.loss_pct}%`;
      const rtt = document.createElement("span");
      rtt.className = local.last_ok ? "rtt ok" : "rtt bad";
      rtt.textContent = `Last ping: ${statusText(local)}`;
      card.stats.append(sent, lost, loss, rtt);
    }

    // One bar row per instance: own row first (always – also when muted,
    // so it can be unmuted), then the peers (sorted). A row exists for
    // every instance that measures the host OR has it muted. Muted rows
    // are dimmed and carry no bars. Only the last row gets minute labels.
    const srcs = new Set(Object.keys(sources));
    for (const [pid, hosts] of Object.entries(mutedFor)) {
      if (hosts.has(host)) srcs.add(pid);
    }
    const wanted = [data.self,
                    ...[...srcs].filter(s => s !== data.self).sort()];
    for (const [src, row] of [...card.rowStates]) {
      if (!wanted.includes(src)) {
        row.rowEl.remove();
        card.rowStates.delete(src);
      }
    }

    // Clean check for the merged view: no losses in the window from any
    // instance (muted rows excluded – they are not pinged on purpose);
    // at least one ping in the window. Losses always force the
    // individual rows back.
    const windowStart = windowEnd - WINDOW_SECONDS;
    let anyWindow = false;
    let anyLoss = false;
    const activeSrcs = [];
    for (const src of wanted) {
      if (isMuted(src, host)) continue;
      activeSrcs.push(src);
      const [entries, losses] = windowCounts(sources[src], windowStart);
      if (entries) anyWindow = true;
      if (losses) anyLoss = true;
    }
    const clean = anyWindow && !anyLoss;
    const mergeActive = clean
      && !localStorage.getItem(expandedKey(host));

    // Collapse toggle: only meaningful while the host is clean
    card.collapseBtn.style.display = clean ? "" : "none";
    card.collapseBtn.textContent = mergeActive ? "⊞" : "⊟";
    card.collapseBtn.title = mergeActive
      ? "Show individual bars (no losses in the window)"
      : "Merge bars again (no losses in the window)";

    if (mergeActive) {
      card.mergedEl.style.display = "";
      card.mergedLabel.textContent = `all OK (${activeSrcs.length})`;
      const hiddenMuted = wanted.filter(
        (s) => isMuted(s, host)).length;
      card.mergedLabel.title = "No losses in this window from any "
        + "instance – click for the per-instance history"
        + (hiddenMuted
          ? ` · ${hiddenMuted} muted instance${hiddenMuted > 1 ? "s" : ""} `
            + "hidden (⊞ shows them)"
          : "");
      card.mergedSrc = activeSrcs[0];
    } else {
      card.mergedEl.style.display = "none";
      card.mergedSrc = null;
    }

    wanted.forEach((src) => {
      const st = sources[src] || EMPTY_STATUS;
      const row = ensureRow(card, src, host);
      const rowMuted = isMuted(src, host);
      // Merged view saves space: ALL rows hide – muted ones included.
      // ⊞ reveals them again, each with its 🔊 unmute button.
      const hide = mergeActive;
      row.rowEl.classList.toggle("hidden-row", hide);
      if (hide) return; // no strip work while merged
      row.label.textContent = src;
      row.label.className = `strip-label ${rowMuted ? "muted"
        : (st.last_ok ? "ok" : "bad")}`;
      row.label.title = rowMuted
        ? `${src}: muted for this host`
        : `${src}: ${st.sent} sent, ${st.lost} lost `
          + `(${st.loss_pct}%) – click to show the history`;
      row.mute.classList.toggle("active", rowMuted);
      row.mute.textContent = rowMuted ? "🔊" : "🔇";
      row.mute.title = rowMuted
        ? `Unmute: let ${src} ping ${host} again`
        : `Mute: ${src} stops pinging ${host}`;
      row.rowEl.classList.toggle("muted-row", rowMuted);
      // Enforce canonical order (moves the existing node)
      card.rowsEl.appendChild(row.rowEl);
      if (rowMuted) clearStrip(row);
      else renderStrip(row, st, windowEnd);
    });
    renderAxis(card.axis, windowEnd);
  }
  for (const [name, card] of cards) {
    if (!seen.has(name)) {
      card.root.remove();
      cards.delete(name);
    }
  }
  emptyHint.classList.toggle("hidden", data.hosts.length > 0);
}

// -- Mesh graph (SVG, full mesh of instances) ---------------------------------

function lossColor(st) {
  if (!st || !st.sent) return "#5a6472";
  const hue = 120 - 1.2 * Math.min(100, st.loss_pct);
  return `hsl(${hue}, 65%, 45%)`;
}

function edgePath(p1, p2, off) {
  const [x1, y1] = p1;
  const [x2, y2] = p2;
  const mx = (x1 + x2) / 2;
  const my = (y1 + y2) / 2;
  const dx = x2 - x1;
  const dy = y2 - y1;
  const len = Math.hypot(dx, dy) || 1;
  const nx = -dy / len;
  const ny = dx / len;
  return `M ${x1} ${y1} Q ${mx + nx * off} ${my + ny * off} ${x2} ${y2}`;
}

function buildMesh(data) {
  const nodes = [data.self, ...data.peers.map(p => p.id)];
  const edges = Object.keys(data.links)
    .filter(key => key.includes(ARROW))
    .map(key => key.split(ARROW))
    .filter(([src, dst]) => nodes.includes(src) && nodes.includes(dst));

  const width = meshGraphEl.clientWidth || 800;
  const sig = `${width}|${nodes.join(",")}|${edges.map(e => e.join(ARROW)).join(",")}`;
  if (meshEls && meshEls.sig === sig) return { nodes, edges, sig };

  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("width", width);
  svg.setAttribute("height", 380);
  const cx = width / 2;
  const cy = 190;
  const radius = Math.min(width, 380) / 2 - 50;
  const pos = {};
  nodes.forEach((id, i) => {
    const angle = (i / nodes.length) * 2 * Math.PI - Math.PI / 2;
    pos[id] = [cx + radius * Math.cos(angle), cy + radius * Math.sin(angle)];
  });

  const nodeEls = new Map();
  const edgeEls = new Map();

  svg.addEventListener("click", () => {
    meshEls.focus = null;
    applyFocus();
  });

  for (const [src, dst] of edges) {
    const path = document.createElementNS(SVG_NS, "path");
    // Constant offset: each direction bulges to its own left –
    // the two directions of a pair thus lie on opposite
    // sides of the straight line.
    path.setAttribute("d", edgePath(pos[src], pos[dst], 12));
    path.setAttribute("fill", "none");
    path.setAttribute("stroke-width", 2);
    path.setAttribute("stroke-linecap", "round");
    path.style.cursor = "pointer";
    const title = document.createElementNS(SVG_NS, "title");
    path.appendChild(title);
    path.addEventListener("click", (event) => {
      event.stopPropagation();
      openDetail({ kind: "link", key: `${src}${ARROW}${dst}` });
    });
    svg.appendChild(path);
    edgeEls.set(`${src}${ARROW}${dst}`, { path, title, src, dst });
  }

  for (const id of nodes) {
    const g = document.createElementNS(SVG_NS, "g");
    g.style.cursor = "pointer";
    const circle = document.createElementNS(SVG_NS, "circle");
    circle.setAttribute("cx", pos[id][0]);
    circle.setAttribute("cy", pos[id][1]);
    circle.setAttribute("r", 14);
    const label = document.createElementNS(SVG_NS, "text");
    label.setAttribute("x", pos[id][0]);
    label.setAttribute("y", pos[id][1] + 30);
    label.setAttribute("text-anchor", "middle");
    label.textContent = id;
    g.append(circle, label);
    g.addEventListener("click", (event) => {
      event.stopPropagation();
      meshEls.focus = meshEls.focus === id ? null : id;
      applyFocus();
    });
    svg.appendChild(g);
    nodeEls.set(id, { circle, label });
  }

  meshGraphEl.replaceChildren(svg);
  meshEls = { sig, svg, nodes: nodeEls, edges: edgeEls, focus: null, pos };
  return { nodes, edges, sig };
}

function applyFocus() {
  if (!meshEls) return;
  for (const [key, el] of meshEls.edges) {
    const touches = !meshEls.focus
      || el.src === meshEls.focus || el.dst === meshEls.focus;
    el.path.style.opacity = touches ? 0.9 : 0.15;
  }
}

function renderMesh(data) {
  const { nodes, edges } = buildMesh(data);
  meshHintEl.classList.toggle("hidden", data.peers.length > 0);
  const peersById = {};
  for (const peer of data.peers) peersById[peer.id] = peer;

  for (const [key, el] of meshEls.edges) {
    const st = data.links[key];
    el.path.setAttribute("stroke", lossColor(st));
    el.title.textContent = st
      ? `${key}: ${st.sent} sent, ${st.lost} lost (${st.loss_pct}%), `
        + `last RTT ${statusText(st)}`
      : key;
  }
  for (const id of meshEls.nodes.keys()) {
    const el = meshEls.nodes.get(id);
    const self = id === data.self;
    const online = self || (peersById[id] && peersById[id].online);
    el.circle.setAttribute("fill", online ? "#1b2027" : "#22262c");
    el.circle.setAttribute("stroke",
      self ? "#3b82f6" : online ? "#9aa4b2" : "#4a515b");
    el.circle.setAttribute("stroke-width", 2);
    el.label.setAttribute("fill", online ? "#e6e6e6" : "#7d8694");
  }
  applyFocus();
}

// -- Detail panel -------------------------------------------------------------

// -- TLS / Fingerprint-Pinning ---------------------------------------------------

const tlsOwnEl = document.getElementById("tls-own");
const tlsPinsEl = document.getElementById("tls-pins");
const tlsPinForm = document.getElementById("tls-pin-form");

tlsPinForm.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const target = document.getElementById("tls-pin-target").value.trim();
  const fp = document.getElementById("tls-pin-fp").value.trim();
  try {
    await api("POST", "/api/mesh/pin", { target, fingerprint: fp });
    clearError();
    tlsPinForm.reset();
    refresh();
  } catch (err) {
    showError(`Could not set pin: ${err.message}`);
  }
});

function renderTls(data) {
  tlsOwnEl.replaceChildren();
  tlsPinsEl.replaceChildren();
  const status = document.createElement("div");
  status.className = "peer-status";
  if (data.tls) {
    status.textContent = "TLS active. Fingerprint of this instance (pin it on every peer):";
    const code = document.createElement("code");
    code.className = "fp";
    code.textContent = data.fingerprint || "–";
    status.appendChild(document.createElement("br"));
    status.appendChild(code);
  } else {
    status.textContent = "TLS is OFF – mesh sync runs in plaintext. "
      + "Use --tls to encrypt and pin the fingerprint on all peers.";
  }
  tlsOwnEl.appendChild(status);

  const pins = data.pins || [];
  if (!pins.length) {
    const none = document.createElement("div");
    none.className = "none";
    none.textContent = "No pins set.";
    tlsPinsEl.appendChild(none);
  }
  for (const p of pins) {
    const row = document.createElement("div");
    row.className = "peer-row";
    const target = document.createElement("span");
    target.className = "peer-name";
    target.textContent = p.target + (p.name ? ` (${p.name})` : "");
    const fp = document.createElement("code");
    fp.className = "fp status";
    fp.textContent = (p.fingerprint || "").slice(0, 27) + "…";
    fp.title = p.fingerprint || "";
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = "Remove";
    remove.addEventListener("click", async () => {
      try {
        await api("DELETE", "/api/mesh/pin", { target: p.target });
        clearError();
        refresh();
      } catch (err) {
        showError(`Could not remove pin: ${err.message}`);
      }
    });
    row.append(target, fp, remove);
    tlsPinsEl.appendChild(row);
  }
}

// -- Peer authorization -------------------------------------------------------

const peerPendingEl = document.getElementById("peer-pending");
const peerRejectedEl = document.getElementById("peer-rejected");
const peerTrustEl = document.getElementById("peer-trust");
const peerModeEl = document.getElementById("peer-mode");

function peerIp(urls) {
  const u = (urls || [])[0] || "";
  return u.replace(/^https?:\/\//, "").split(":")[0] || "–";
}

function peerActionButton(label, action, pid) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.textContent = label;
  btn.addEventListener("click", async () => {
    try {
      await api("POST", `/api/mesh/${action}`, { id: pid });
      clearError();
      refresh();
    } catch (err) {
      showError(`${label} failed: ${err.message}`);
    }
  });
  return btn;
}

function renderPeerAuth(data) {
  const pending = data.pending || [];
  const rejected = data.rejected || [];
  const trust = data.trust || [];
  peerPendingEl.replaceChildren();
  peerRejectedEl.replaceChildren();
  peerTrustEl.replaceChildren();
  peerModeEl.textContent = data.auth_mode === "anchor"
    ? "Mode: trust anchor active – anchor-signed peers are authorized "
      + "automatically (the anchor is the approval). Revoke/Reject "
      + "overrides this."
    : "Mode: open join – requests (name + IP) appear here and "
      + "need approval before they receive data.";

  if (!pending.length) {
    const none = document.createElement("div");
    none.className = "none";
    none.textContent = "No open authorization requests.";
    peerPendingEl.appendChild(none);
  }
  for (const p of pending) {
    const row = document.createElement("div");
    row.className = "peer-row";
    const name = document.createElement("span");
    name.className = "peer-name";
    name.textContent = p.id;
    const ip = document.createElement("span");
    ip.className = "peer-ip";
    ip.textContent = peerIp(p.urls);
    const fpEl = document.createElement("span");
    fpEl.className = "peer-fp";
    const fpv = p.fingerprint || "";
    fpEl.textContent = fpv ? fpv.slice(0, 23) + "…" : "–";
    fpEl.title = fpv || "No fingerprint in the request (peer without TLS?)";
    const info = document.createElement("span");
    info.className = "peer-status";
    const waiting = Math.max(0, Math.round(Date.now() / 1000 - p.since));
    info.textContent = `waiting ${waiting}s`;
    const approve = peerActionButton("Authorize", "approve", p.id);
    const reject = peerActionButton("Reject", "reject", p.id);
    row.append(name, ip, fpEl, info, approve, reject);
    peerPendingEl.appendChild(row);
  }

  for (const r of rejected) {
    const row = document.createElement("div");
    row.className = "peer-row";
    const name = document.createElement("span");
    name.className = "peer-name";
    name.textContent = r.id;
    const info = document.createElement("span");
    info.className = "peer-status rejected";
    info.textContent = "rejected";
    const allow = peerActionButton("Allow again", "approve", r.id);
    row.append(name, info, allow);
    peerRejectedEl.appendChild(row);
  }

  for (const t of trust) {
    const row = document.createElement("div");
    row.className = "peer-row";
    const name = document.createElement("span");
    name.className = "peer-name";
    name.textContent = t.id;
    const status = document.createElement("span");
    status.className = `peer-status ${t.status}`;
    status.textContent = t.status === "authorized"
      ? "authorized" : `revoked (since ${new Date(t.ts * 1000)
        .toLocaleTimeString()})`;
    row.append(name, status);
    if (t.status === "authorized") {
      row.appendChild(peerActionButton("Revoke", "revoke", t.id));
    } else {
      // Lift a revoke (also re-admits peers in anchor mode, where the
      // revoke overrides the anchor)
      row.appendChild(peerActionButton("Allow again", "approve", t.id));
    }
    peerTrustEl.appendChild(row);
  }
}

function openDetail(sel) {
  detailSel = sel;
  detailStrip = makeStrip();
  detailAxis = makeAxis();
  detailStripEl.replaceChildren(detailStrip.strip, detailAxis.el);
  detailEl.classList.remove("hidden");
  renderDetail();
}

function closeDetail() {
  detailSel = null;
  detailEl.classList.add("hidden");
}

function renderDetail(windowEnd) {
  if (!detailSel || !lastData) return;
  let status;
  let title;
  if (detailSel.kind === "host") {
    const sources = lastData.measurements[detailSel.host] || {};
    status = sources[detailSel.src] || EMPTY_STATUS;
    title = `${detailSel.host} ${ARROW} measurement from ${detailSel.src}`;
  } else {
    status = lastData.links[detailSel.key] || EMPTY_STATUS;
    title = detailSel.key.replace(ARROW, " pings ");
  }
  detailTitle.textContent = title;

  detailStats.textContent = "";
  const sent = document.createElement("span");
  sent.textContent = `Sent: ${status.sent}`;
  const lost = document.createElement("span");
  lost.textContent = `Lost: ${status.lost}`;
  const loss = document.createElement("span");
  loss.textContent = `Loss: ${status.loss_pct}%`;
  const rtt = document.createElement("span");
  rtt.className = status.last_ok ? "rtt ok" : "rtt bad";
  rtt.textContent = `Last ping: ${statusText(status)}`;
  detailStats.append(sent, lost, loss, rtt);

  renderStrip(detailStrip, status, windowEnd);
  renderAxis(detailAxis, windowEnd);
}

// -- Rendering / Polling ------------------------------------------------------

function computeWindowEnd(data) {
  let end = Date.now() / 1000;
  const consider = (st) => {
    const history = st && st.history;
    if (history && history.length) {
      end = Math.max(end, history[history.length - 1].t);
    }
  };
  for (const sources of Object.values(data.measurements || {})) {
    for (const st of Object.values(sources)) consider(st);
  }
  for (const st of Object.values(data.links || {})) consider(st);
  return end;
}

function render(data) {
  lastData = data;
  const windowEnd = computeWindowEnd(data);
  renderHosts(data, windowEnd);
  renderMesh(data);
  renderTls(data);
  renderPeerAuth(data);
  renderDetail(windowEnd);
}

async function refresh() {
  try {
    const data = await api("GET", "/api/mesh/view");
    clearError();
    render(data);
  } catch (err) {
    showError(`Engine unreachable: ${err.message}`);
  }
}

// -- Actions ------------------------------------------------------------------

addForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const name = addInput.value.trim();
  if (!name) return;
  try {
    await api("POST", "/api/hosts", { host: name });
    addInput.value = "";
    clearError();
    refresh();
  } catch (err) {
    showError(`Could not add host "${name}": ${err.message}`);
  }
});

resetAllBtn.addEventListener("click", async () => {
  try {
    await api("POST", "/api/reset", {});
    clearError();
    refresh();
  } catch (err) {
    showError(`Reset failed: ${err.message}`);
  }
});

detailClose.addEventListener("click", closeDetail);
detailEl.addEventListener("click", (event) => {
  if (event.target === detailEl) closeDetail();
});

// -- Tabs ----------------------------------------------------------------------

function showTab(name) {
  const mesh = name === "mesh";
  tabHosts.classList.toggle("active", !mesh);
  tabMesh.classList.toggle("active", mesh);
  hostsViewEl.classList.toggle("hidden", mesh);
  meshViewEl.classList.toggle("hidden", !mesh);
  if (location.hash !== `#${name}`) location.hash = `#${name}`;
  if (mesh && lastData) renderMesh(lastData);
}

tabHosts.addEventListener("click", () => showTab("hosts"));
tabMesh.addEventListener("click", () => showTab("mesh"));
window.addEventListener("hashchange", () =>
  showTab(location.hash === "#mesh" ? "mesh" : "hosts"));

// Recalculate scale/graph on window resize
window.addEventListener("resize", () => {
  if (!lastData) return;
  meshEls = null; // Rebuild the graph (different width)
  render(lastData);
});

showTab(location.hash === "#mesh" ? "mesh" : "hosts");

// Deep link into the detail panel: ?detail=host:<host>:<src> or ?detail=link:<key>
const detailParam = new URLSearchParams(location.search).get("detail");
if (detailParam) {
  if (detailParam.startsWith("host:")) {
    const [, host, src] = detailParam.split(":");
    openDetail({ kind: "host", host, src });
  } else if (detailParam.startsWith("link:")) {
    openDetail({ kind: "link", key: detailParam.slice(5) });
  }
}

refresh();
setInterval(refresh, 1000);
// Shared parts of the list-and-detail pages: sortable headers, figure strips, bars, and line charts drawn as plain SVG.
import { esc } from "./depth.js?v=3";
import { price } from "./chart.js?v=1";

export const pct = (v, digits = 2) => (Number.isFinite(v) ? `${Number(v.toFixed(digits)) > 0 ? "+" : ""}${v.toFixed(digits).replace(/^-(?=[0.]+$)/, "")}%` : "—");
export const tone = v => (v >= 0.05 ? "pos" : v <= -0.05 ? "neg" : "");  // What rounds to 0.0% has no side.
export const clock = ts => new Date(ts * 1000).toLocaleTimeString("id-ID", { hour: "2-digit", minute: "2-digit" });
export const when = ts => `${new Date(ts * 1000).toLocaleDateString("id-ID", { day: "numeric", month: "short" })} ${clock(ts)}`;

/** `cols`: [key, label, note, extra class]. A key of null cannot be sorted. */
export function heads(cols, sort) {
  return cols.map(([key, label, note = "", cls = "r"]) => {
    const on = key && sort[0] === key;
    const text = `${label}${on ? (sort[1] < 0 ? " ↓" : " ↑") : ""}`;
    return `<th class="${cls}" data-name="${esc(label)}"${on ? ` aria-sort="${sort[1] < 0 ? "descending" : "ascending"}"` : ""}>${key ? `<button type="button" class="th-sort${on ? " on" : ""}" data-sort="${esc(key)}">${text}</button>` : text}${note ? `<small>${note}</small>` : ""}</th>`;
  }).join("");
}

/** Same column again flips the order. Missing values always stay last. */
export const nextSort = (sort, key) => (sort[0] === key ? [key, -sort[1]] : [key, -1]);
export function sorted(rows, sort, value) {
  const of = r => value(r, sort[0]);
  return [...rows].sort((a, b) => {
    const [x, y] = [of(a), of(b)];
    if (x == null || y == null) return (x == null) - (y == null);
    return (typeof x === "string" ? x.localeCompare(y) : x - y) * sort[1];
  });
}

export const segment = (name, items, on, label) => `<div class="seg" data-seg="${name}" role="group" aria-label="${label}">${items.map(([k, t]) => `<button type="button" data-v="${k}" class="${k === on ? "on" : ""}" aria-pressed="${k === on}">${t}</button>`).join("")}</div>`;

export const figures = (items, cls = "") => `<dl class="figures ${cls}">${items.map(([name, value, note = "", mood = ""]) => `<div><dt>${name}</dt><dd class="${mood}">${value}</dd>${note ? `<dd class="note">${note}</dd>` : ""}</div>`).join("")}</dl>`;

/** Horizontal bars from a shared zero line. Buttons when `pick` is given. */
export function bars(items, picked) {
  const top = Math.max(...items.map(i => Math.abs(i.value || 0)), 1e-9);
  return `<ul class="bars">${items.map(i => {
    const w = (Math.abs(i.value || 0) / top) * 50, inner = `<span class="bar-name">${esc(i.name)}</span>
      <svg viewBox="0 0 100 8" preserveAspectRatio="none" aria-hidden="true"><line x1="50" x2="50" y1="0" y2="8" /><rect class="${i.value < 0 ? "down" : "up"}" x="${i.value < 0 ? 50 - w : 50}" y="1" width="${w}" height="6" /></svg>
      <b class="${tone(i.value)}">${pct(i.value)}</b>`;
    return `<li>${i.key ? `<button type="button" data-lane="${esc(i.key)}" aria-pressed="${i.key === picked}">${inner}</button>` : `<div>${inner}</div>`}</li>`;
  }).join("")}</ul>`;
}

/**
 * line: [[ts, value]]. rects: [from, to|null, low, high, side]. A readout under the chart follows the pointer.
 * Text is drawn at real pixel size, so the chart is redrawn when its box changes width.
 */
export function plot(el, { line, rects = [], fmt = price, zero = null, label, height = 210, kind = "price" }) {
  const draw = () => {
    const width = Math.round(el.clientWidth);
    if (!width) return;
    el.dataset.w = width;
    if (line.length < 2) { el.innerHTML = `<p class="muted">Grafiknya muncul setelah beberapa menit data.</p>`; return; }
    const values = line.map(p => p[1]), [t0, t1] = [line[0][0], line[line.length - 1][0]];
    let lo = Math.min(...values, zero ?? Infinity), hi = Math.max(...values, zero ?? -Infinity);
    const seen = rects.filter(r => (r[1] ?? t1) >= t0 && r[0] <= t1);
    // Bins far from the price would flatten the line, so they may add at most half of its height on each side.
    const span = hi - lo || Math.abs(hi) * 0.01 || 1, [min, max] = [lo - span / 2, hi + span / 2];
    for (const r of seen) { lo = Math.min(lo, Math.max(r[2], min)); hi = Math.max(hi, Math.min(r[3], max)); }
    const pad = (hi - lo || span) * 0.06; lo -= pad; hi += pad;
    const ticks = [0, 1, 2, 3].map(i => lo + ((hi - lo) * (i + 0.5)) / 4);
    const right = Math.max(...ticks.map(v => fmt(v).length)) * 6.8 + 12, w = width - right, h = height - 20;
    const X = t => ((t - t0) / (t1 - t0 || 1)) * w, Y = v => ((hi - v) / (hi - lo)) * h;
    const last = values[values.length - 1], cls = kind === "price" ? "pl-line" : `pl-line ${last < 0 ? "down" : "up"}`;
    const n = Math.max(2, Math.min(5, Math.floor(w / 90))), days = t1 - t0 > 86400;
    el.innerHTML = `<svg width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" role="img" aria-label="${esc(label)}, terakhir ${esc(fmt(last))}">
      ${ticks.map(v => `<line class="ac-grid" x1="0" x2="${w}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" /><text class="ac-text" x="${w + 6}" y="${(Y(v) + 4).toFixed(1)}">${esc(fmt(v))}</text>`).join("")}
      ${zero == null ? "" : `<line class="ac-grid zero" x1="0" x2="${w}" y1="${Y(zero).toFixed(1)}" y2="${Y(zero).toFixed(1)}" />`}
      ${Array.from({ length: n }, (_, i) => { const t = t0 + ((t1 - t0) * (i + 0.5)) / n; return `<text class="ac-text" text-anchor="middle" x="${X(t).toFixed(1)}" y="${height - 4}">${days ? when(t).replace(/ \d\d.\d\d$/, "") : clock(t)}</text>`; }).join("")}
      ${seen.map(r => { const [a, b] = [Math.max(0, X(r[0])), Math.min(w, X(r[1] ?? t1))], [y, z] = [Math.max(0, Y(r[3])), Math.min(h, Y(r[2]))]; return z <= y ? "" : `<rect class="pl-${r[4]}" x="${a.toFixed(1)}" y="${y.toFixed(1)}" width="${Math.max(1.5, b - a).toFixed(1)}" height="${Math.max(2, z - y).toFixed(1)}" />`; }).join("")}
      <polyline class="${cls}" points="${line.map(p => `${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`).join(" ")}" />
      <line class="ac-cross" y1="0" y2="${h}" visibility="hidden" /></svg><p class="ac-read">${when(t1)} · ${esc(fmt(last))}</p>`;
    const svg = el.firstElementChild, cross = svg.querySelector(".ac-cross"), read = el.lastElementChild;
    svg.onpointermove = e => {
      const t = t0 + Math.min(1, Math.max(0, (e.clientX - svg.getBoundingClientRect().left) / w)) * (t1 - t0);
      const p = line.reduce((x, y) => (Math.abs(y[0] - t) < Math.abs(x[0] - t) ? y : x));
      const r = seen.find(x => x[0] <= p[0] && (x[1] ?? t1) >= p[0]);
      cross.setAttribute("visibility", "visible"); cross.setAttribute("x1", X(p[0])); cross.setAttribute("x2", X(p[0]));
      read.textContent = `${when(p[0])} · ${fmt(p[1])}${rects.length ? (r ? ` · ${r[4] === "bid" ? "beli" : "jual"} di ${price(r[2])} sampai ${price(r[3])}` : " · pegang SOL") : ""}`;
    };
  };
  draw();
  if (el.dataset.watched) return;
  el.dataset.watched = "1";
  new ResizeObserver(() => { if (el.isConnected && Math.abs(el.clientWidth - el.dataset.w) > 1) el.redraw(); }).observe(el);
}
export function showPlot(el, spec) {
  el.redraw = () => plot(el, spec);
  plot(el, spec);
}

/** The shell of the detail pane. It is rebuilt only for a new item, so an open menu or a scroll position survives a refresh. */
export function pane(id, title, note, actions = "") {
  const root = document.querySelector("#detailPane");
  if (root.dataset.item !== id) {
    root.innerHTML = `<button type="button" class="btn detail-back" data-back>← Kembali ke daftar</button><div class="dh"><div><h2></h2><p class="muted"></p></div><div class="dh-acts"></div></div><div class="pane-body"></div>`;
    root.dataset.item = id;
    root.scrollTop = 0;
  }
  root.querySelector(".dh h2").textContent = title;
  root.querySelector(".dh p").textContent = note;
  const acts = root.querySelector(".dh-acts");
  if (acts.dataset.html !== actions) { acts.innerHTML = actions; acts.dataset.html = actions; }
  return root.querySelector(".pane-body");
}

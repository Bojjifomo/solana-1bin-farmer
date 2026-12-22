// Per-bin liquidity histogram. Offsets are normalized: negative is always the SOL (bid) side.
export function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

const SIZES = [0.25, 0.5, 1, 2];
const COL = 20, PLOT_TOP = 30, PLOT_H = 84, BASE = PLOT_TOP + PLOT_H;
const ok = Number.isFinite;
const sol = v => (v >= 100 ? v.toFixed(0) : v >= 1 ? v.toFixed(2) : v.toFixed(3));
const signed = n => (n > 0 ? `+${n}` : String(n));

export function depthStats(data) {
  const at = offset => data.view.find(b => b.offset === offset)?.total;
  const [target, second, third] = [at(-1), at(-2), at(-3)];
  // Walls and air pockets are claims about real liquidity, so estimates never get one.
  const known = data.source !== "estimated" && target > 0 && ok(second) && ok(third);
  return {
    target,
    wall: known ? (second + third) / target : null,
    air: known ? [-2, -3].filter(o => at(o) < target * 0.1) : [],
    known,
  };
}

function histogram(data, stats, size, mine, picked) {
  const radius = data.radius || 8;
  const own = offset => (offset >= mine.lower && offset <= mine.upper ? size / (mine.upper - mine.lower + 1) : 0);
  const max = Math.max(...data.view.map(b => b.total + (mine.task ? 0 : own(b.offset))), 0.001);
  const h = v => (v / max) * PLOT_H;
  const x = offset => (offset + radius) * COL;
  const columns = [];
  for (let offset = -radius; offset <= radius; offset++) {
    const b = data.view.find(v => v.offset === offset);
    const parts = [];
    let top = BASE;
    const bar = (value, cls) => {
      const height = value > 0 ? Math.max(1.5, h(value)) : 0;
      top -= height;
      if (height) parts.push(`<rect class="${cls}" x="${x(offset) + 1}" y="${top.toFixed(1)}" width="${COL - 2}" height="${height.toFixed(1)}" />`);
    };
    if (b) {
      bar(b.sol, "dz-sol");
      bar(b.tok_sol_eq, "dz-tok");
    }
    if (own(offset)) {
      if (mine.task) parts.push(`<rect class="dz-own-frame" x="${x(offset) + 1}" y="${(top - 2).toFixed(1)}" width="${COL - 2}" height="${(BASE - top + 2).toFixed(1)}" />`);
      else bar(own(offset), "dz-own");
    }
    const label = offset === 0 ? "0" : offset % 2 ? "" : signed(offset);
    columns.push(`<g class="dz-col${offset === picked ? " on" : ""}" data-offset="${offset}">
      <rect class="dz-hit" x="${x(offset)}" y="${PLOT_TOP - 4}" width="${COL}" height="${PLOT_H + 22}" />
      ${parts.join("")}
      ${stats.air.includes(offset) ? `<text class="dz-air" x="${x(offset) + COL / 2}" y="${(top - 4).toFixed(1)}">AIR</text>` : ""}
      ${b ? "" : `<text class="dz-axis" x="${x(offset) + COL / 2}" y="${BASE - 4}">?</text>`}
      ${label ? `<text class="dz-axis${offset === 0 ? " dz-zero" : ""}" x="${x(offset) + COL / 2}" y="${BASE + 13}">${label}</text>` : ""}
    </g>`);
  }
  const wall = stats.known
    ? `<path class="dz-wall" d="M${x(-3) + 1} 20v-5H${x(-1) - 1}v5" /><text class="dz-note" x="${x(-2)}" y="11">Wall ${stats.wall.toFixed(1)}×</text>`
    : "";
  return `<svg class="dz" viewBox="0 0 ${(radius * 2 + 1) * COL} ${BASE + 18}" role="img" aria-label="Liquidity per bin, from ${-radius} to +${radius}">
    <line class="dz-base" x1="0" x2="${(radius * 2 + 1) * COL}" y1="${BASE}" y2="${BASE}" />
    <line class="dz-mid" x1="${x(0) + COL / 2}" x2="${x(0) + COL / 2}" y1="20" y2="${BASE}" />
    <text class="dz-note" x="${x(0) + COL / 2}" y="11">Active</text>
    ${wall}${columns.join("")}</svg>`;
}

function readout(data, offset, size, mine) {
  const b = data.view.find(v => v.offset === offset);
  if (!b) return `Bin ${signed(offset)} · outside the inspected range`;
  const step = (data.bin_step_bps || 0) / 10000;
  const move = ((1 + step) ** offset - 1) * 100;
  const own = !mine.task && offset >= mine.lower && offset <= mine.upper;
  return `Bin ${signed(offset)} (${move >= 0 ? "+" : ""}${move.toFixed(2)}%) · ${sol(b.sol)} SOL + ${sol(b.tok_sol_eq)} in token`
    + (own ? ` · you ${((100 * size) / (size + b.total)).toFixed(1)}%` : "");
}

function sparkline(history) {
  if (history.length < 2) return `<div class="muted">No history yet. It builds from verified scans while the app runs.</div>`;
  const values = history.map(h => h.share_pct);
  const [min, max] = [Math.min(...values), Math.max(...values)];
  const span = Math.max(max - min, 0.01);
  const t0 = history[0].ts, t1 = history[history.length - 1].ts;
  const points = history.map(h => `${(((h.ts - t0) / Math.max(t1 - t0, 1)) * 336 + 2).toFixed(1)},${(30 - ((h.share_pct - min) / span) * 26).toFixed(1)}`);
  const minutes = Math.round((t1 - t0) / 60);
  return `<svg class="dz-spark" viewBox="0 0 340 34" role="img" aria-label="Share of the entry bin over time"><polyline points="${points.join(" ")}" /></svg>
    <div class="depth-axis"><span>${minutes} min ago ${values[0].toFixed(1)}%</span><span>now ${values[values.length - 1].toFixed(1)}%</span></div>`;
}

/** `task` is an open task on this pool. Without one, the planned bid is drawn as a ghost bar. */
export function renderDepth(box, { data, error, size, bins, task, picked, onPick }) {
  if (!data) {
    box.innerHTML = `<div class="depth-head"><span class="kv-k">Bin Depth</span></div><p class="muted" role="status">${error ? `Depth unavailable. ${esc(error)}` : "Loading depth…"}</p>`;
    return;
  }
  const mine = task
    ? { task, lower: task.lower_bin_id - task.active_bin_id, upper: task.upper_bin_id - task.active_bin_id }
    : { lower: -bins, upper: -1 };
  const stats = depthStats(data);
  const age = data.observed_at ? Math.max(0, Math.round(Date.now() / 1000 - data.observed_at)) : null;
  const source = { onchain: "On-chain", scan: "On-chain at last scan", estimated: "Estimated, not observed" }[data.source];
  const fee = data.effective_fee_pct ?? data.base_fee_pct;
  const step = (data.bin_step_bps || 0) / 100;
  const share = v => (stats.target > 0 ? `${((100 * v) / (v + stats.target)).toFixed(1)}%` : "—");
  const pick = picked ?? -1;
  const wallText = !stats.known ? "Unverified"
    : stats.air.length ? `Air pocket at ${stats.air.join(", ")}` : stats.wall >= 1.5 ? "Support wall" : "Thin support";

  box.innerHTML = `
    <div class="depth-head">
      <span class="kv-k">Bin Depth ±${data.radius}</span>
      <span class="${data.source === "estimated" ? "warn" : "muted"} mono">${source}${age != null ? ` · ${age}s ago` : ""}</span>
    </div>
    <div class="dz-legend">
      <span class="k-sol">Bid (SOL)</span><span class="k-tok">Ask (token)</span>
      <span class="k-own">${task ? `Your ${task.dry_run ? "paper" : "LIVE"} bin` : "Your planned bid"}</span>
    </div>
    ${histogram(data, stats, size, mine, pick)}
    <label class="dz-pick"><span class="kv-k">Inspect bin</span>
      <input type="range" id="depthPick" min="${-data.radius}" max="${data.radius}" step="1" value="${pick}" aria-describedby="depthRead" /></label>
    <output class="plan-preview" id="depthRead" for="depthPick">${readout(data, pick, size, mine)}</output>
    <div class="kv-k">Your share of bin −1 after dilution</div>
    <div class="dz-shares">${SIZES.map(v => `<div class="${v === size ? "on" : ""}"><span>${v} SOL</span><b>${share(v)}</b></div>`).join("")}</div>
    <div class="micro-grid">
      <div><div class="kv-k">${data.effective_fee_pct != null ? "Effective" : "Base"} fee vs bin step</div>
        <div class="kv-v">${ok(fee) && step ? `${fee.toFixed(2)}% / ${step.toFixed(2)}% = ${(fee / step).toFixed(1)}×` : "—"}</div></div>
      <div><div class="kv-k">Below your bid</div><div class="kv-v ${stats.air.length ? "neg" : stats.wall >= 1.5 ? "pos" : ""}">${wallText}</div></div>
    </div>
    <div class="kv-k dz-gap">Crowding decay · share of bin −1</div>
    ${sparkline(data.history || [])}`;

  const show = offset => {
    box.querySelector("#depthPick").value = String(offset);
    box.querySelector("#depthRead").textContent = readout(data, offset, size, mine);
    for (const g of box.querySelectorAll(".dz-col")) g.classList.toggle("on", Number(g.dataset.offset) === offset);
    onPick(offset);
  };
  box.querySelector("#depthPick").addEventListener("input", e => show(Number(e.target.value)));
  for (const g of box.querySelectorAll(".dz-col")) {
    g.addEventListener("pointerenter", () => show(Number(g.dataset.offset)));
    g.addEventListener("click", () => show(Number(g.dataset.offset)));
  }
}

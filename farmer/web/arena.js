// Paper Arena view: leaderboard, graduation checklist, equity and cost charts, strategy lock.
import { esc } from "./depth.js?v=2";

const $ = sel => document.querySelector(sel);
const view = { ledger: "1.0", selected: null, data: null, formVersion: null };
let api, notify, refresh;

const num = (v, digits = 2, suffix = "") => (Number.isFinite(v) ? v.toFixed(digits) + suffix : "—");
const signed = (v, digits = 4) => (Number.isFinite(v) ? `${v >= 0 ? "+" : ""}${v.toFixed(digits)}` : "—");
const tone = v => (v > 0 ? "pos" : v < 0 ? "neg" : "");
const letter = p => p.id.toLowerCase();

const STATUS = {
  NOT_ENOUGH_DATA: ["Not enough data", "badge-SKIP"],
  NOT_QUALIFIED: ["Not qualified", "badge-CAREFUL"],
  QUALIFIED: ["Qualified", "badge-info"],
  CONFIRMED: ["✓ Confirmed", "badge-OPEN"],
  REJECTED: ["✗ Rejected", "badge-WAIT"],
};
const STRESS = {
  NOT_ENOUGH_DATA: ["Not enough data", "badge-SKIP"],
  SURVIVES: ["✓ Survives", "badge-OPEN"],
  FAILS: ["✗ Fails", "badge-WAIT"],
};
const badge = ([label, cls]) => `<span class="badge ${cls}">${label}</span>`;

function progress(p) {
  const v = p.verdict;
  const checks = v.confirm ? v.confirm.checks : v.checks;
  const [c, t] = [checks.find(x => x.key === "cycles"), checks.find(x => x.key === "tokens")];
  const goal = x => x.need.replace(">= ", "");
  return `${v.confirm ? "New: " : ""}${c.value}/${goal(c)} cycles · ${t.value}/${goal(t)} tokens`;
}

function leaderboard(presets) {
  const rows = [...presets].sort((a, b) => b.ledgers[view.ledger].net_sol - a.ledgers[view.ledger].net_sol || a.id.localeCompare(b.id));
  return `<div class="tablewrap"><table>
    <thead><tr><th>Preset<small>version</small></th><th class="r">Net SOL<small>closed cycles</small></th>
      <th>Graduation<small>progress</small></th><th class="r">Ex-best token<small>bp per cycle</small></th>
      <th class="r">Profit factor</th><th class="r">Win rate</th><th class="r">Max DD<small>of bankroll</small></th>
      <th>1.5× stress</th></tr></thead>
    <tbody>${rows.map(p => {
      const m = p.ledgers[view.ledger];
      return `<tr class="${p.id === view.selected ? "selected" : ""}" data-id="${p.id}">
        <td><button type="button" class="pool-select arena-pick" data-id="${p.id}" aria-pressed="${p.id === view.selected}"><i class="key key-${letter(p)}"></i>${esc(p.name)}</button>
          <div class="pool-sub">${esc(p.strategy_id)}${p.custom ? " · custom" : ""} · ${m.open_cycles} open</div></td>
        <td class="r ${tone(m.net_sol)}"><strong>${signed(m.net_sol)}</strong></td>
        <td>${badge(STATUS[p.verdict.status])}<div class="pool-sub">${progress(p)}</div></td>
        <td class="r ${tone(m.loto_bp)}">${signed(m.loto_bp, 1)}</td>
        <td class="r">${m.no_losses ? "No losses" : num(m.profit_factor)}</td>
        <td class="r">${num(m.win_rate_pct, 0, "%")}</td>
        <td class="r">${m.cycles ? num(m.max_drawdown_pct, 1, "%") : "—"}</td>
        <td>${badge(STRESS[p.verdict.stress])}</td></tr>`;
    }).join("")}</tbody></table></div>`;
}

function equityChart(presets, width) {
  const series = presets.map(p => ({ p, pts: p.ledgers[view.ledger].curve })).filter(s => s.pts.length);
  if (!series.length) return `<p class="muted">No closed cycles yet. Lines appear after the first exit.</p>`;
  const H = 210, left = 52, right = 26, top = 10, bottom = 24;
  const times = series.flatMap(s => s.pts.map(q => q[0]));
  const values = [0, ...series.flatMap(s => s.pts.map(q => q[1]))];
  const [t0, t1] = [Math.min(...times), Math.max(...times)];
  let [lo, hi] = [Math.min(...values), Math.max(...values)];
  const pad = Math.max((hi - lo) * 0.06, 0.0005);
  [lo, hi] = [lo - pad, hi + pad];
  const x = t => left + ((t - t0) / Math.max(t1 - t0, 1)) * (width - left - right);
  const y = v => top + ((hi - v) / (hi - lo)) * (H - top - bottom);
  const digits = hi - lo < 0.05 ? 4 : hi - lo < 0.5 ? 3 : 2;
  const grid = [lo + pad, 0, hi - pad].filter((v, i, all) => i === 1 || Math.abs(y(v) - y(all[1])) > 14)
    .map(v => `<line class="ac-grid${v === 0 ? " zero" : ""}" x1="${left}" x2="${width - right}" y1="${y(v)}" y2="${y(v)}" /><text class="ac-text" x="${left - 6}" y="${y(v) + 4}" text-anchor="end">${v.toFixed(digits)}</text>`).join("");
  // Equity only changes when a cycle closes, so steps are the honest shape.
  const lines = series.map(({ p, pts }) => {
    const d = pts.reduce((path, [t, v]) => `${path}H${x(t).toFixed(1)}V${y(v).toFixed(1)}`, `M${left} ${y(0).toFixed(1)}`);
    return `<path class="ac-line line-${letter(p)}" d="${d}H${width - right}" />`;
  }).join("");
  const ends = series.map(({ p, pts }) => ({ id: p.id, y: y(pts[pts.length - 1][1]) })).sort((a, b) => a.y - b.y);
  ends.forEach((e, i) => { if (i) e.y = Math.max(e.y, ends[i - 1].y + 13); });
  const over = ends[ends.length - 1].y - (H - bottom);
  if (over > 0) ends.forEach(e => { e.y -= over; });
  const labels = ends.map(e => `<text class="ac-text strong" x="${width - right + 6}" y="${e.y + 4}">${e.id}</text>`).join("");
  const day = t => new Date(t * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  return `<svg class="ac" id="equity" width="${width}" height="${H}" viewBox="0 0 ${width} ${H}" role="img" aria-label="Cumulative net SOL per preset. The leaderboard has the same totals.">
      ${grid}${lines}${labels}
      <text class="ac-text" x="${left}" y="${H - 6}">${day(t0)}</text><text class="ac-text" x="${width - right}" y="${H - 6}" text-anchor="end">${day(t1)}</text>
      <line class="ac-cross" id="cross" y1="${top}" y2="${H - bottom}" visibility="hidden" /></svg>
    <div class="ac-read mono" id="equityRead">Hover or tap the chart for values</div>`;
}

function bindEquity(presets, width) {
  const svg = $("#equity");
  if (!svg) return;
  const series = presets.map(p => ({ p, pts: p.ledgers[view.ledger].curve })).filter(s => s.pts.length);
  const times = series.flatMap(s => s.pts.map(q => q[0]));
  const [t0, t1] = [Math.min(...times), Math.max(...times)];
  const show = e => {
    const px = Math.min(width - 26, Math.max(52, ((e.clientX - svg.getBoundingClientRect().left) / svg.getBoundingClientRect().width) * width));
    const t = t0 + ((px - 52) / (width - 78)) * (t1 - t0);
    const line = $("#cross");
    line.setAttribute("x1", px);
    line.setAttribute("x2", px);
    line.setAttribute("visibility", "visible");
    $("#equityRead").textContent = `${new Date(t * 1000).toLocaleString()} · ` + series.map(({ p, pts }) =>
      `${p.id} ${signed(pts.filter(q => q[0] <= t + 0.5).pop()?.[1] ?? 0, 4)}`).join(" · ");
  };
  svg.addEventListener("pointermove", show);
  svg.addEventListener("pointerdown", show);
}

function waterfall(p, width) {
  const w = p.ledgers[view.ledger].waterfall;
  const steps = [
    ["Gross fees", w.gross_fee_sol], ["Adverse markout", -w.adverse_markout_sol], ["Exit slippage", -w.exit_slippage_sol],
    ["Gas and priority", -w.priority_and_tx_fee_sol], ["Transfer tax", -w.transfer_tax_sol],
    ["Rent and bin arrays", -(w.rent_friction_sol + w.bin_array_rent_sol)],
  ];
  if (!p.ledgers[view.ledger].cycles) return `<p class="muted">No closed cycles yet for ${esc(p.name)}.</p>`;
  let running = 0;
  const bars = steps.map(([label, v]) => { const from = running; running += v; return { label, v, from, to: running }; });
  bars.push({ label: "True net", v: w.true_net_pnl_sol, from: 0, to: w.true_net_pnl_sol, net: true });
  const ends = bars.flatMap(b => [b.from, b.to, 0]);
  const [lo, hi] = [Math.min(...ends), Math.max(...ends)];
  const left = 128, right = 72, row = 27;
  const x = v => left + ((v - lo) / Math.max(hi - lo, 1e-9)) * (width - left - right);
  return `<svg class="ac" width="${width}" height="${bars.length * row + 4}" viewBox="0 0 ${width} ${bars.length * row + 4}" role="img" aria-label="Fees against costs for ${esc(p.name)}">
    <line class="ac-grid zero" x1="${x(0)}" x2="${x(0)}" y1="0" y2="${bars.length * row}" />
    ${bars.map((b, i) => `<text class="ac-text${b.net ? " strong" : ""}" x="0" y="${i * row + 18}">${b.label}</text>
      <rect class="${b.net ? "wf-net" : b.v >= 0 ? "wf-up" : "wf-down"}" x="${Math.min(x(b.from), x(b.to)).toFixed(1)}" y="${i * row + 6}" width="${Math.max(1.5, Math.abs(x(b.to) - x(b.from))).toFixed(1)}" height="16" rx="2" />
      <text class="ac-text strong" x="${width}" y="${i * row + 18}" text-anchor="end">${signed(b.v)}</text>`).join("")}</svg>
    <p class="muted">Not credited: ${num(p.ledgers[view.ledger].unscored_chatter_sol, 4)} SOL of possible fees from trades between observations.</p>`;
}

function checklist(p) {
  const v = p.verdict;
  const item = c => `<li class="${c.ok ? "ok" : "bad"}">${esc(c.label)}: <b class="mono">${c.key === "p" && c.value === 0 ? "< 0.001" : c.value ?? "—"}</b> <span class="muted">needs ${esc(c.need.replace(">=", "≥").replace("<=", "≤"))}</span></li>`;
  return `<div class="arena-gates">
    <div><h3>1 · Qualify</h3><ul class="rs">${v.checks.map(item).join("")}</ul></div>
    <div><h3>2 · Confirm on new tokens</h3>${v.confirm ? `<ul class="rs">${v.confirm.checks.map(item).join("")}</ul>`
      : `<p class="muted">Starts after qualifying. Needs 30 new cycles on 10 tokens this preset has never traded, checked once.</p>`}</div></div>`;
}

function lockPanel(strategy) {
  const lock = strategy.current;
  if (strategy.error) return `<div class="refusal" role="alert"><b>Strategy lock ignored</b>${esc(strategy.error)}</div>`;
  if (!lock) return "";
  return `<div class="arena-lock"><span class="badge badge-OPEN">LOCKED ${esc(lock.strategy_id)}</span>
    <span>${esc(lock.name)} · lock v${lock.version} · ${new Date(lock.locked_at * 1000).toLocaleString()} · ${STATUS[lock.status_at_lock][0]} at lock${lock.override_reason ? ` · <b class="warn">Override:</b> ${esc(lock.override_reason)}` : ""}</span>
    <span class="spacer"></span><button type="button" class="btn" id="unlockBtn">Unlock</button></div>`;
}

export function renderArena(data) {
  if (data) view.data = data;
  data = view.data;
  const root = $("#arenaRoot");
  if (!data || $("#view-arena").hidden) return;
  view.selected ??= data.presets[0]?.id;
  const p = data.presets.find(x => x.id === view.selected);
  const toggle = $("#arenaToggle");
  toggle.textContent = data.enabled ? "Stop new entries" : "Start arena";
  toggle.className = `btn ${data.enabled ? "" : "btn-primary"}`;
  $("#arenaNote").textContent = data.error || data.note || "Stopped";
  $("#arenaRpc").textContent = data.rpc.calls != null ? `RPC ${data.rpc.calls.toLocaleString()} / ${(data.rpc.cap || 0).toLocaleString()} today` : "";
  $("#arenaCount").textContent = String(data.open.filter(c => c.ledger === "1.0").length);
  if (!p) {
    root.innerHTML = `<div class="refusal" role="alert"><b>Arena unavailable</b>${esc(data.error)}</div>`;
    return;
  }
  const inner = root.clientWidth - 28;
  const width = Math.floor(innerWidth > 1080 ? (inner - 24) / 2 : inner);
  const focused = document.activeElement?.closest?.("#arenaRoot .arena-pick")?.dataset.id;
  root.innerHTML = `
    ${data.feed_error && data.enabled ? `<div class="refusal"><b>Data feed</b>${esc(data.feed_error)}</div>` : ""}
    ${lockPanel(data.strategy)}
    ${leaderboard(data.presets)}
    <div class="arena-charts">
      <figure><figcaption>Cumulative net SOL</figcaption>
        <div class="dz-legend">${data.presets.map(q => `<span><i class="key key-${letter(q)}"></i>${q.id} ${esc(q.name)}</span>`).join("")}</div>
        ${equityChart(data.presets, width)}</figure>
      <figure><figcaption>${esc(p.name)}: fees against costs</figcaption>${waterfall(p, width)}</figure>
    </div>
    <div class="arena-section">
      <div class="arena-title"><h2>${esc(p.name)} · graduation</h2>${badge(STATUS[p.verdict.status])}
        <span class="spacer"></span><button type="button" class="btn ${p.verdict.lockable ? "btn-primary" : ""}" id="lockOpen">${p.verdict.lockable ? "Lock winning strategy" : "Lock with override"}</button></div>
      ${checklist(p)}
      ${p.verdict.blockers.length ? `<p class="muted">Lock blocked: ${esc(p.verdict.blockers.join(". ").replace(/_/g, " "))}.</p>` : ""}
    </div>
    <div class="arena-section"><div class="arena-title"><h2>Recent cycles</h2></div>
      ${data.recent.length ? `<div class="tablewrap"><table><thead><tr><th>Cycle</th><th class="r">Net SOL</th><th class="r">Fees</th><th class="r">Flips</th><th>Exit</th></tr></thead>
      <tbody>${data.recent.map(r => `<tr><td><strong>${esc(r.symbol)}</strong> <span class="pool-sub">${esc(r.strategy_id)} · ${r.ledger}×</span></td>
        <td class="r ${tone(r.true_net_pnl_sol)}">${signed(r.true_net_pnl_sol)}</td><td class="r">${num(r.gross_fee_sol, 4)}</td><td class="r">${r.rebalance_count}</td>
        <td>${esc(r.close_reason)}${r.flags?.length ? `<div class="pool-sub">${esc(r.flags.join(", ").replace(/_/g, " "))}</div>` : ""}</td></tr>`).join("")}</tbody></table></div>`
      : `<p class="muted">Nothing closed yet. A cycle usually takes minutes to hours.</p>`}</div>`;

  for (const row of root.querySelectorAll("tr[data-id]")) {
    row.addEventListener("click", () => { view.selected = row.dataset.id; renderArena(); });
  }
  if (focused) root.querySelector(`.arena-pick[data-id="${focused}"]`)?.focus();
  bindEquity(data.presets, width);
  $("#lockOpen").addEventListener("click", () => openLock(p));
  $("#unlockBtn")?.addEventListener("click", async () => {
    if (!window.confirm("Unlock this strategy? It stays in the lock history.")) return;
    await act("/api/strategy/unlock", { confirm: true }, "Strategy unlocked");
  });
  hydrateControl(data.presets.find(x => x.id === "D"));
}

function openLock(p) {
  const v = p.verdict;
  $("#lockTitle").textContent = `Lock ${p.name} (${p.strategy_id})`;
  $("#lockFacts").innerHTML = `<li class="${v.status === "CONFIRMED" ? "ok" : "bad"}">Status: ${STATUS[v.status][0]}</li>
    <li class="${v.net_with_open_sol > 0 ? "ok" : "bad"}">Net with open cycles valued at exit: ${signed(v.net_with_open_sol)} SOL</li>
    <li class="${v.stress === "SURVIVES" ? "ok" : "warn"}">1.5× stress: ${STRESS[v.stress][0]}</li>`;
  $("#lockOverride").hidden = v.lockable;
  $("#lockReason").required = !v.lockable;
  $("#lockForm").reset();
  $("#lockForm").dataset.id = p.strategy_id;
  $("#lockModal").showModal();
}

const FIELDS = ["take_profit_pct", "stop_loss_pct", "rebalance_delay_sec", "max_hold_hours", "crowding_drop_pct",
  "min_effective_ratio", "min_wall_ratio"];

function hydrateControl(p) {
  // Only refill when the version changes, so typing is never overwritten by a refresh.
  if (!p || view.formVersion === p.strategy_id) return;
  view.formVersion = p.strategy_id;
  for (const f of FIELDS) $(`#p_${f}`).value = p.params[f] ?? "";
}

async function act(path, body, message) {
  try {
    await api(path, { method: "POST", body: JSON.stringify(body) });
    notify(message);
    await refresh();
    return true;
  } catch (err) {
    notify(err.message);
    return false;
  }
}

export function initArena(tools) {
  ({ api, notify, refresh } = tools);
  $("#arenaToggle").addEventListener("click", () => {
    const on = view.data?.enabled;
    act(`/api/arena/${on ? "stop" : "start"}`, {}, on ? "No new entries. Open cycles run to their exit." : "Paper Arena started");
  });
  for (const b of document.querySelectorAll("#ledgerSeg button")) {
    b.addEventListener("click", () => {
      view.ledger = b.dataset.l;
      for (const o of document.querySelectorAll("#ledgerSeg button")) {
        o.classList.toggle("on", o === b);
        o.setAttribute("aria-pressed", String(o === b));
      }
      renderArena();
    });
  }
  $("#lockCancel").addEventListener("click", () => $("#lockModal").close());
  $("#lockForm").addEventListener("submit", async e => {
    e.preventDefault();
    const done = await act("/api/strategy/lock", {
      strategy_id: e.target.dataset.id, confirm: $("#lockConfirm").checked, override_reason: $("#lockReason").value,
    }, "Strategy locked. Live trading is unchanged.");
    if (done) $("#lockModal").close();
  });
  $("#controlForm").addEventListener("submit", e => {
    e.preventDefault();
    const params = Object.fromEntries(FIELDS.map(f => [f, $(`#p_${f}`).value === "" ? null : Number($(`#p_${f}`).value)]));
    act("/api/arena/preset", { id: "D", name: "Custom", params }, "Preset D saved as a new version with zero cycles");
  });
  $("#controlReset").addEventListener("click", () => act("/api/arena/preset", { id: "D", params: null }, "Preset D follows your farmer settings again"));
  let timer;
  window.addEventListener("resize", () => { clearTimeout(timer); timer = setTimeout(() => renderArena(), 150); });
}

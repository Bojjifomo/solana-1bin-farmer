// Coin Lab view: pick a coin, compare every bin placement on paper, follow the AUTO variant.
import { esc } from "./depth.js?v=2";

const $ = sel => document.querySelector(sel);
let api, notify, refresh, last;

const signed = (v, digits = 4) => (Number.isFinite(v) ? `${v >= 0 ? "+" : ""}${v.toFixed(digits)}` : "—");
const tone = v => (v > 0 ? "pos" : v < 0 ? "neg" : "");
const MODE = { flip: "Flip to ask", swap: "Swap to SOL" };

function place(l) {
  return l.bins > 1 ? `bins −${l.offset} to −${l.offset + l.bins - 1}` : `bin −${l.offset}`;
}
const name = l => (l.offset ? `${MODE[l.oor_mode]} · ${place(l)}` : "");

function spark(curve) {
  if (curve.length < 2) return "";
  const values = curve.map(p => p[1]);
  const [lo, hi] = [Math.min(0, ...values), Math.max(0, ...values)];
  const y = v => (22 - ((v - lo) / Math.max(hi - lo, 1e-6)) * 20).toFixed(1);
  const points = values.map((v, i) => `${((i / (values.length - 1)) * 88 + 1).toFixed(1)},${y(v)}`).join(" ");
  return `<svg class="lab-spark" width="90" height="24" viewBox="0 0 90 24" aria-hidden="true"><line x1="0" x2="90" y1="${y(0)}" y2="${y(0)}" /><polyline points="${points}" /></svg>`;
}

function economics(c) {
  if (c.fee_pct == null) return "Waiting for a verified on-chain read.";
  if (c.swap_cost_pct == null) return `One crossing earns ${c.fee_pct.toFixed(2)}% after protocol share. No router quote right now, so swaps are charged this pool's own fee.`;
  const cost = Math.max(0, c.swap_cost_pct);
  const edge = c.fee_pct - cost - c.bin_step_pct;
  return `One crossing earns ${c.fee_pct.toFixed(2)}%. Swapping back costs ${cost.toFixed(2)}%, and a one-bin drop costs about ${c.bin_step_pct.toFixed(2)}%. `
    + `Swap mode starts ${edge >= 0 ? "ahead" : "behind"} by ${Math.abs(edge).toFixed(2)}% per down-cross, before gas.`;
}

function autoLine(c) {
  const leader = c.lanes.find(l => l.key === c.leader);
  if (!c.running) return "Stopped. Results stay here until you remove the coin.";
  if (c.warmup_left_sec) return `AUTO starts in ${Math.ceil(c.warmup_left_sec / 60)} min, after watching every variant.`;
  if (!leader) return "AUTO is holding SOL. No variant gained over the last hour.";
  return `AUTO now follows ${name(leader)} · ${c.switches} switches so far.`;
}

const holdName = l => (l.max_hold_hours ? `${l.max_hold_hours}h max` : "No limit");

function holdLine(c) {
  const [base, ...longer] = c.holds;
  if (!base.cycles && longer.every(l => !l.cycles)) return "No exit yet. All three hold the same position until the first 4-hour exit.";
  return `Against 4h max: ${longer.map(l => `${holdName(l)} ${signed(l.net_sol - base.net_sol)} SOL`).join(" · ")}.`;
}

function holdSection(c) {
  if (!c.holds.length) return "";
  const row = l => `<tr><td><strong>${holdName(l)}</strong><div class="pool-sub">longest ${l.longest_h.toFixed(1)}h</div></td>
    <td class="r ${tone(l.net_sol)}"><strong>${signed(l.net_sol)}</strong><div class="pool-sub">${signed((100 * l.net_sol) / c.size_sol, 2)}%</div></td>
    <td>${spark(l.curve)}</td>
    <td class="r">${l.fees_sol.toFixed(4)}</td><td class="r">${l.costs_sol.toFixed(4)}</td>
    <td class="r">${l.wins}/${l.cycles}</td><td class="r">${l.rebalances}</td>
    <td>${l.side ? `Open ${l.held_h.toFixed(1)}h` : "In SOL"}<div class="pool-sub">${esc(l.last_exit)}${l.excluded ? ` · ${l.excluded} with data gaps` : ""}</div></td></tr>`;
  return `<div class="lab-hold"><h3>Max hold test <span class="muted mono">${Math.max(0, (Date.now() / 1000 - c.hold_since) / 3600).toFixed(1)}h</span></h3>
    <p><strong>${holdLine(c)}</strong></p>
    <p class="muted">Same placement (flip to ask, bin −1) and same timing, so only the hold time differs. Take profit and trailing stop are off here. Stop loss and the down-flip limit still apply.</p>
    <div class="tablewrap"><table><thead><tr><th>Max hold</th><th class="r">Net SOL<small>if closed now</small></th><th>Trend</th>
      <th class="r">Fees</th><th class="r">Costs</th><th class="r">Wins<small>closed</small></th><th class="r">Rebalances</th><th>Position<small>last exit</small></th></tr></thead>
      <tbody>${c.holds.map(row).join("")}</tbody></table></div></div>`;
}

function coinSection(c) {
  const auto = c.lanes.find(l => l.key === "auto");
  const fixed = c.lanes.filter(l => l.key !== "auto").sort((a, b) => b.net_sol - a.net_sol);
  const row = l => `<tr class="${l.key === "auto" ? "selected" : ""}">
    <td><strong>${l.key === "auto" ? "AUTO" : name(l)}</strong><div class="pool-sub">${l.key === "auto" ? esc(name(l)) || "in SOL" : l.key === c.leader ? "★ leading the last hour" : ""}</div></td>
    <td class="r ${tone(l.net_sol)}"><strong>${signed(l.net_sol)}</strong><div class="pool-sub">${signed((100 * l.net_sol) / c.size_sol, 2)}%</div></td>
    <td>${spark(l.curve)}</td>
    <td class="r">${l.fees_sol.toFixed(4)}</td><td class="r">${l.costs_sol.toFixed(4)}</td>
    <td class="r">${l.wins}/${l.cycles}</td>
    <td class="r">${l.rebalances}<div class="pool-sub">${l.swaps} swaps</div></td>
    <td>${l.side ? `${l.side === "BID_SOL" ? "Bid" : "Ask"} at ${l.from_active.map(o => (o > 0 ? `+${o}` : o)).join(", ")}` : "In SOL"}
      <div class="pool-sub">${esc(l.last_exit)}${l.excluded ? ` · ${l.excluded} with data gaps` : ""}</div></td></tr>`;
  return `<div class="arena-section" data-id="${esc(c.id)}">
    <div class="arena-title"><h2>${esc(c.symbol)}/SOL</h2><span class="badge badge-info">PAPER ${c.size_sol} SOL each</span>
      <span class="muted mono">${((Date.now() / 1000 - c.started_at) / 3600).toFixed(1)}h${c.observed_at ? ` · data ${Math.max(0, Math.round(Date.now() / 1000 - c.observed_at))}s ago` : ""}</span>
      <span class="spacer"></span>
      ${c.running ? `<button type="button" class="btn lab-stop" data-id="${esc(c.id)}">Stop and close</button>`
        : `<button type="button" class="btn lab-remove" data-id="${esc(c.id)}">Remove</button>`}</div>
    ${c.warnings.length ? `<div class="refusal"><b>Check this coin</b>${esc(c.warnings.join(" · "))}</div>` : ""}
    <p><strong>${autoLine(c)}</strong></p>
    <p class="muted">${economics(c)}</p>
    <div class="tablewrap"><table><thead><tr><th>Variant<small>on out of range</small></th><th class="r">Net SOL<small>if closed now</small></th><th>Trend</th>
      <th class="r">Fees</th><th class="r">Costs</th><th class="r">Wins<small>closed</small></th><th class="r">Rebalances</th><th>Position<small>last exit</small></th></tr></thead>
      <tbody>${row(auto)}${fixed.map(row).join("")}</tbody></table></div>
    ${holdSection(c)}</div>`;
}

export function renderLab(data, pools) {
  if (data) last = data;
  if (pools) hydratePicker(pools);
  if (!last || $("#view-lab").hidden) return;
  const focused = document.activeElement?.closest?.("#labRoot button")?.dataset.id;
  $("#labNote").textContent = `${last.coins.length} of ${last.max_coins} coins`;
  $("#labRoot").innerHTML = `
    ${last.error ? `<div class="refusal" role="alert"><b>Coin Lab unavailable</b>${esc(last.error)}</div>` : ""}
    ${last.feed_error && last.coins.length ? `<div class="refusal"><b>Data feed</b>${esc(last.feed_error)}</div>` : ""}
    ${last.coins.map(coinSection).join("") || `<div class="state-box"><h3>Pick a coin to test</h3>
      <p>Eight placements run side by side on the same live data and re-enter by themselves. After 30 minutes AUTO follows whichever did best over the last hour. A separate test compares holding for 4 hours, 24 hours and without a limit.</p></div>`}
    ${last.coins.length ? `<p class="muted lab-foot">The top fixed variant is chosen in hindsight, so it always looks better than it is. Judge the idea by AUTO. Lab results do not count toward graduation.</p>` : ""}`;
  for (const b of document.querySelectorAll(".lab-stop")) b.addEventListener("click", () => act("/api/lab/stop", { id: b.dataset.id }, "Closing all paper positions"));
  for (const b of document.querySelectorAll(".lab-remove")) b.addEventListener("click", () => act("/api/lab/remove", { id: b.dataset.id }, "Removed. Closed cycles stay in the paper journal."));
  if (focused) document.querySelector(`#labRoot button[data-id="${focused}"]`)?.focus();
}

function hydratePicker(pools) {
  const select = $("#labPool");
  if (document.activeElement === select) return;  // Never change an open menu.
  const keep = select.value;
  select.innerHTML = pools.map(p => `<option value="${esc(p.pool)}">${esc(p.symbol)} · ${p.bin_step_bps}b · ${p.base_fee_pct}% · ${esc(p.pool.slice(0, 4))}</option>`).join("");
  if (pools.some(p => p.pool === keep)) select.value = keep;
}

async function act(path, body, message) {
  try {
    await api(path, { method: "POST", body: JSON.stringify(body) });
    notify(message);
    await refresh();
  } catch (err) {
    notify(err.message);
  }
}

export const startLab = (pool, size) => act("/api/lab/start", { pool, size_sol: size }, "Coin Lab started on paper");

export function initLab(tools) {
  ({ api, notify, refresh } = tools);
  $("#labForm").addEventListener("submit", e => {
    e.preventDefault();
    startLab($("#labPool").value, Number($("#labSize").value));
  });
}

// Model Study: one fixed strategy on many coins, and which kinds of coin suit it.
import { esc } from "./depth.js?v=2";
import { copyText } from "./backlog.js?v=2";

const $ = sel => document.querySelector(sel);
let api, notify, refresh, last;

const pct = v => (Number.isFinite(v) ? `${v >= 0 ? "+" : ""}${v.toFixed(2)}%` : "—");
const tone = v => (v > 0 ? "pos" : v < 0 ? "neg" : "");
const VERDICT = { clear: "badge-OPEN", leaning: "badge-CAREFUL" };
const table = (head, rows) => `<div class="tablewrap"><table><thead><tr>${head}</tr></thead><tbody>${rows}</tbody></table></div>`;

function traits(f) {
  if (!f) return "";
  return [`swing ${f.swing_5m_pct.toFixed(1)}%`, `1h move ${f.move_1h_pct.toFixed(1)}%`, f.age_h == null ? "" : `age ${f.age_h < 48 ? `${f.age_h.toFixed(0)}h` : `${(f.age_h / 24).toFixed(0)}d`}`,
    f.mcap_usd ? `mcap $${f.mcap_usd >= 1e6 ? `${(f.mcap_usd / 1e6).toFixed(1)}M` : `${Math.round(f.mcap_usd / 1e3)}K`}` : ""].filter(Boolean).join(" · ");
}

function side(s) {
  return s.n ? `${esc(s.label)}<div class="pool-sub"><span class="${tone(s.median_pct)}">${pct(s.median_pct)}</span> median · ${s.win_pct}% won · ${s.n} coins</div>`
    : `${esc(s.label)}<div class="pool-sub">no coins yet</div>`;
}

const coinRow = r => `<tr><td><strong>${esc(r.symbol)}</strong>${r.tax_verified ? "" : `<div class="pool-sub">tax unverified</div>`}</td>
  <td class="r ${tone(r.net_4h_pct)}"><strong>${pct(r.net_4h_pct)}</strong></td><td class="r">${pct(r.net_pct)}<div class="pool-sub">${r.hours.toFixed(1)}h</div></td>
  <td class="r">${r.rebalances}</td><td>${traits(r.features)}</td></tr>`;

function runningRow(c) {
  const lane = c.lanes[0], hours = (Date.now() / 1000 - c.started_at) / 3600;
  return `<tr><td><strong>${esc(c.symbol)}</strong><div class="pool-sub">${c.calm ? "calm" : "other"}</div></td>
    <td class="r ${tone(lane.net_sol)}"><strong>${pct((100 * lane.net_sol) / c.size_sol)}</strong></td>
    <td class="r">${hours.toFixed(1)}h<div class="pool-sub">${c.net_4h_pct == null ? "of 4h" : "extended, ahead at 4h"}</div></td><td class="r">${lane.rebalances}</td><td>${traits(c.features)}</td></tr>`;
}

function verdictLine(ev) {
  const calm = ev.patterns[0];
  if (ev.coins < ev.target) return `${ev.coins} of ${ev.target} coins finished. Too early to judge${ev.coins ? ", so read the tables as a preview" : ""}.`;
  if (calm.verdict === "too few coins") return `${ev.coins} coins finished, but one of the two groups is still too small.`;
  if (calm.verdict === "no difference") return `${ev.coins} coins finished. Calm coins did not do reliably better, so the pattern from the wallets does not hold here.`;
  return `${ev.coins} coins finished. ${calm.high.median_pct > calm.low.median_pct ? "Calm coins did better" : "Calm coins did worse"} (${calm.verdict}).`;
}

export function renderStudy(data) {
  if (data) last = data;
  if (!last || $("#view-lab").hidden) return;
  const ev = last.evaluation;
  const button = $("#studyToggle");
  button.textContent = last.enabled ? "Stop study" : "Start study";
  button.classList.toggle("btn-primary", !last.enabled);
  $("#studyNote").textContent = last.enabled ? "Running day and night" : "Off";
  const coins = "<th>Coin</th><th class=\"r\">Net at 4h</th><th class=\"r\">Net at end</th><th class=\"r\">Moves</th><th>At entry</th>";
  $("#studyRoot").innerHTML = `
    ${last.error ? `<div class="refusal" role="alert"><b>Model Study unavailable</b>${esc(last.error)}</div>` : ""}
    ${last.enabled && last.feed_error ? `<div class="refusal"><b>Data feed</b>${esc(last.feed_error)}</div>` : ""}
    <p><strong>${verdictLine(ev)}</strong></p>
    <p class="muted">Copies the two wallets: ${last.size_sol} SOL, one bin under the price, follows the price, never swaps. It picks coins by itself and runs three at a time.
      ${last.discarded ? `${last.discarded} interrupted trials were thrown away. ` : ""}${esc(last.note)}</p>
    ${last.running.length ? `<h3>Running now</h3>${table("<th>Coin</th><th class=\"r\">Net now</th><th class=\"r\">Time</th><th class=\"r\">Moves</th><th>At entry</th>", last.running.map(runningRow).join(""))}` : ""}
    ${ev.coins ? `<h3>What the coins have in common</h3>
      <p class="muted">All coins: ${pct(ev.overall.median_pct)} median, ${pct(ev.overall.mean_pct)} average${ev.mean_without_best3_pct == null ? "" : `, ${pct(ev.mean_without_best3_pct)} without the best three`}, ${ev.overall.win_pct}% won. Measured 4 hours after entry.</p>
      ${table("<th>Trait at entry</th><th>One side</th><th>Other side</th><th>Verdict</th>", ev.patterns.map(p => `<tr><td>${esc(p.name)}</td><td>${side(p.low)}</td><td>${side(p.high)}</td>
        <td><span class="badge ${VERDICT[p.verdict] || "badge-SKIP"}">${esc(p.verdict)}</span></td></tr>`).join(""))}` : ""}
    ${ev.suits.length ? `<h3>Suited the model</h3>${table(coins, ev.suits.map(coinRow).join(""))}` : ""}
    ${ev.avoid.length ? `<h3>Did not suit it</h3>${table(coins, ev.avoid.map(coinRow).join(""))}` : ""}`;
}

export function initStudy(tools) {
  ({ api, notify, refresh } = tools);
  $("#studyToggle").addEventListener("click", async () => {
    try {
      const enabled = !last?.enabled;
      await api("/api/study", { method: "POST", body: JSON.stringify({ enabled }) });
      notify(enabled ? "Model Study started on paper" : "Study stopped. Finished coins are kept.");
      await refresh();
    } catch (err) {
      notify(err.message);
    }
  });
  $("#studyCopy").addEventListener("click", async () => {
    try {
      const { report } = await api("/api/study/report");
      $("#studyReport").hidden = false;
      await copyText(report, $("#studyReport"));
    } catch (err) {
      notify(err.message);
    }
  });
}

import { esc, renderDepth } from "./depth.js?v=2";
import { initArena, renderArena } from "./arena.js?v=2";
import { initLab, renderLab, startLab } from "./lab.js?v=2";
import { initStudy, renderStudy } from "./study.js?v=1";
import { initBacklog, loadBacklog, renderBacklog, reportClient } from "./backlog.js?v=2";

const state = {
  view: "radar",
  microColumns: false,
  mode: "asym",
  win: "1h",
  selectedPool: null,
  status: null,
  screener: null,
  tasks: [],
  journal: null,
  settings: null,
  watchlist: new Set(),
  feed: [],
  backtest: null,
  loading: true,
  error: null,
  draftBins: null,
  draftSol: null,
  arena: null,
  useLock: true,
  settingsError: null,
  depth: {},
  depthPick: -1,
  formDirty: false,
};

const $ = sel => document.querySelector(sel);
const $$ = sel => Array.from(document.querySelectorAll(sel));

function fmtUsd(v) {
  const n = Number(v || 0);
  if (n >= 1e6) return `$${(n / 1e6).toFixed(2)}M`;
  if (n >= 1e3) return `$${(n / 1e3).toFixed(1)}k`;
  return `$${n.toFixed(0)}`;
}

function fmtSol(v, signed = false) {
  const n = Number(v || 0);
  return `${signed && n >= 0 ? "+" : ""}${n.toFixed(4)}`;
}

function fmtPct(v, signed = false) {
  const n = Number(v || 0);
  return `${signed && n >= 0 ? "+" : ""}${n.toFixed(2)}%`;
}

const metric = (value, suffix = "", decimals = 2) =>
  Number.isFinite(value) ? value.toFixed(decimals) + suffix : "—";

function toast(msg) {
  const el = $("#toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.add("hidden"), 2800);
}

async function apiJson(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  }).catch(err => {
    reportClient(`Server unreachable: ${err.message}`, path);
    err.reported = true;
    throw err;
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok || data.ok === false) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function switchView(view) {
  if (view !== state.view) state.previousView = state.view;
  state.view = view;
  $("#detailPane").hidden = view !== "radar";
  $(".workspace").classList.toggle("single", view !== "radar");
  window.scrollTo(0, 0);
  for (const b of $$(".topnav .tab")) b.setAttribute("aria-selected", String(b.dataset.view === view));
  for (const b of $$(".bottomnav button")) b.classList.toggle("on", b.dataset.view === view);
  for (const sec of $$(".left > section")) sec.hidden = sec.id !== `view-${view}`;
  if (view === "backtest" && !state.backtest) runBacktest();
  if (view === "arena") renderArena();
  if (view === "lab") { renderLab(); renderStudy(); }
  if (view === "backlog") renderBacklog();
}

function setMode(mode) {
  state.mode = mode;
  for (const b of $$("#modeSeg button")) b.classList.toggle("on", b.dataset.m === mode);
  if (mode === "all") $("#minRatioFilter").value = "0";
  renderRadar();
  renderDetail();
}

function liveGateIssues(r) {
  const reasons = [...(r.gate_notes || []), ...(r.hard_bans || []).map(b => b.label)];
  if (r.sample || state.screener?.source !== "live-meteora") reasons.unshift("Sample data");
  if (!r.sample && (!r.oldest_observation ||
      Date.now() / 1000 - r.oldest_observation > (state.settings?.microstructure?.max_age_sec ?? 120))) {
    reasons.push("Fresh scan required");
  }
  return [...new Set(reasons)];
}

function renderTopBar() {
  const st = state.status;
  if (!st) return;
  $("#verTag").textContent = `v${st.version}`;

  const active = state.tasks.filter(t => t.status !== "CLOSED");
  const deployed = active.reduce((a, t) => a + Number(t.initial_sol || 0), 0);
  const stacked = active.reduce((a, t) => a + Number(t.liquidity_sol_eq || 0), 0);
  const fees = active.reduce((a, t) => a + Number(t.fees_earned_sol || 0), 0);
  const pnl = active.reduce((a, t) => a + Number(t.pnl_sol || 0), 0);

  $("#taskCount").textContent = String(active.length);
  $("#stDeployed").textContent = deployed.toFixed(2);
  $("#stStacked").textContent = stacked.toFixed(2);
  $("#stFees").textContent = fees.toFixed(3);
  const pnlEl = $("#stPnl");
  pnlEl.textContent = `${pnl >= 0 ? "+" : ""}${pnl.toFixed(3)}`;
  pnlEl.className = pnl > 0 ? "pos" : pnl < 0 ? "neg" : "";

  const r = st.regime || { yield: "--", activity: "--", trend: "--" };
  const rc = $("#regimeChip");
  rc.textContent = `● ${r.yield} · ${r.trend}`;
  rc.className = `chip ${r.trend === "Falling" ? "danger" : "live"}`;

  const liveTasks = active.filter(t => !t.dry_run);
  const live = liveTasks.length > 0 || st.live_enabled;
  $("#modeChip").textContent = live ? "LIVE" : "DRY-RUN";
  $("#modeChip").className = live ? "chip danger" : "chip paper";
  $("#walletChip").textContent = st.offline ? "Offline" : st.wallet?.configured ? "Wallet connected" : "Read only";
  $("#practiceBar").classList.toggle("live", live);
  $("#modeMessage").textContent = live
    ? `LIVE · ${liveTasks.length} open live tasks · ${st.live_enabled ? "Real funds at risk" : "Execution unavailable"}`
    : `DRY-RUN · ${st.offline ? "Offline sample pools" : st.source === "fallback-sample" ? "Market feed unavailable · sample pools" : "Paper positions"} · 1-click start on any Asymmetrical pool`;
  if (state.settingsError) $("#modeMessage").textContent = `Settings file problem: ${state.settingsError}. Safe defaults are active and live opens are blocked. Reset settings to continue.`;

  // Reconciliation lockout panel
  const blocked = active.filter(t => t.status === "requires_attention");
  const panel = $("#attention");
  panel.hidden = !blocked.length;
  panel.innerHTML = blocked.map(t => `
    <div class="attn-item">
      <strong>Reconciliation required · ${esc(t.symbol)} · ${esc(t.last_error)}</strong>
      <p>Trading paused. Verify the position and every signature on-chain before releasing this lock.</p>
      <div class="mono">Task ${esc(t.task_id)} · Position ${esc(t.position_pubkey || "pending")} · Operation ${esc(t.operation_id)}</div>
      ${(t.reconciliation || []).map(rec => `<div class="mono">${esc(rec.leg || rec.action)} ${esc(rec.state)} ${esc(rec.sig)} ${esc(rec.position)} ${rec.feeLamports != null ? esc(rec.feeLamports) + " lamports" : ""}</div>`).join("")}
      <div class="attn-actions">
        <button class="btn" type="button" data-reconcile="${esc(t.task_id)}" data-res="pause">Mark Reconciled (Pause)</button>
        <button class="btn btn-danger" type="button" data-reconcile="${esc(t.task_id)}" data-res="close">Mark Reconciled (Close)</button>
      </div>
    </div>`).join("");
  panel.querySelectorAll("button[data-reconcile]").forEach(btn => {
    btn.addEventListener("click", async () => {
      const tid = btn.dataset.reconcile;
      const resolution = btn.dataset.res;
      try {
        await apiJson(`/api/tasks/${encodeURIComponent(tid)}/reconcile`, {
          method: "POST",
          body: JSON.stringify({ resolution, note: "Verified in cockpit" }),
        });
        toast(`Task ${tid} reconciled (${resolution})`);
        await refreshAll();
      } catch (e) {
        toast(`Reconcile error: ${e.message}`);
      }
    });
  });

  const pools = state.screener?.pools || [];
  const asymCount = pools.filter(p => p.asym_pass).length;
  const trigCount = pools.filter(p => p.entry_trigger && p.entry_trigger !== "NONE" && !(p.hard_bans || []).length).length;
  $("#nAsym").textContent = String(asymCount);
  $("#nTrig").textContent = String(trigCount);
  $("#nWatch").textContent = String(state.watchlist.size);
  $("#nAll").textContent = String(pools.length);
}

function filteredPools() {
  const q = ($("#qSearch").value || "").trim().toLowerCase();
  const minRatio = Number($("#minRatioFilter").value || 0);
  return (state.screener?.pools || []).filter(r => {
    if (state.mode === "asym" && !r.asym_pass) return false;
    if (state.mode === "triggers" && (!r.entry_trigger || r.entry_trigger === "NONE" || (r.hard_bans || []).length)) return false;
    if (state.mode === "watch" && !state.watchlist.has(r.pool)) return false;
    const ratio = Math.max(Number(r.fee_binstep_ratio || 0), Number(r.effective_ratio || 0));
    if (state.mode !== "triggers" && state.mode !== "watch" && ratio < minRatio) return false;
    if (q && !r.symbol.toLowerCase().includes(q) && !r.pool.toLowerCase().includes(q)) return false;
    return true;
  });
}

const microCols = [
  ["Eff. fee", "Base + var."], ["Wall", "Air pocket"], ["Bin-0 skew", "SOL share"],
  ["Toxicity", "Flow · route"], ["Freshness", "Confidence"], ["Net EV/h", "After costs"], ["Crowding", "Exit status"],
];

function microCells(r) {
  const age = r.oldest_observation ? Math.max(0, Date.now() / 1000 - r.oldest_observation) : null;
  const stale = age != null && age > (state.settings?.microstructure?.max_age_sec ?? 120);
  const task = state.tasks.find(t => t.pool === r.pool && t.status !== "CLOSED");
  const flag = (v, yes, no) => (v == null ? "Unknown" : v ? yes : no);
  const cells = [
    [metric(r.effective_fee_pct, "%", 3), `${metric(r.base_fee_pct, "", 1)} + ${metric(r.variable_fee_pct, "", 3)}`],
    [metric(r.support_wall_ratio, "×"), flag(r.air_pocket_risk, "Pocket risk", "Buffered"), r.air_pocket_risk],
    [metric(r.bin0_sol_share_pct, "%", 1), flag(r.depletion_risk, "Depleted", "Available"), r.depletion_risk],
    [metric(r.toxicity_score, "/100", 0), r.route_share == null ? "Unknown" : `${metric(r.flow_symmetry * 100, "%", 0)} · ${metric(r.route_share * 100, "%", 0)}`, r.toxicity_score >= 75],
    [r.sample ? "Sample" : metric(age, "s", 0), r.sample ? "Offline" : stale ? "Stale" : r.confidence, stale],
    [metric(r.modeled_net_ev_hr_pct, "%", 3), "Modeled", r.modeled_net_ev_hr_pct < 0],
    [task ? metric(task.current_bin_share_pct, "%", 1) : "—", r.crowding_exit || task?.crowding_exit ? "EXIT" : task ? "Tracking" : "No task", task?.crowding_exit],
  ];
  return cells.map(([val, note, danger], i) => `<td class="r observation ${danger ? "neg" : ""}" data-label="${microCols[i][0]}">
    <strong>${esc(val)}</strong><div class="pool-sub">${esc(note)}</div></td>`).join("");
}

async function quickStartPool(poolObj, solAmount) {
  const fcfg = state.settings?.farmer || {};
  const lim = fcfg.default_limits || {};
  try {
    await apiJson("/api/tasks/create", {
      method: "POST",
      body: JSON.stringify({
        pool: poolObj.pool,
        symbol: poolObj.symbol,
        token_mint: poolObj.token_mint,
        bin_step_bps: poolObj.bin_step_bps,
        base_fee_pct: poolObj.base_fee_pct,
        bins: fcfg.default_bins ?? 1,
        start_sol: solAmount,
        rebalance_delay_sec: fcfg.rebalance_delay_sec ?? 6,
        dry_run: true,
        limits: {
          take_profit_pct: lim.take_profit_pct ?? 20,
          stop_loss_pct: lim.stop_loss_pct ?? -10,
          trailing_stop_trigger_pct: lim.trailing_stop_trigger_pct ?? 10,
          trailing_stop_drop_pct: lim.trailing_stop_drop_pct ?? 5,
        },
      }),
    });
    toast(`Started 1-Bin Paper (${solAmount} SOL) on ${poolObj.symbol}/SOL`);
    switchView("farmer");
    await refreshAll();
  } catch (err) {
    toast(err.message);
  }
}

function renderRadar() {
  const root = $("#radarRoot");
  if (state.loading) {
    root.innerHTML = `<div class="skel"></div><div class="skel"></div><div class="skel"></div>`;
    return;
  }
  if (state.error) {
    root.innerHTML = `<div class="state-box"><h3>Scan error</h3><p>${esc(state.error)}</p><button type="button" class="btn btn-primary" id="retryScan">Retry Scan</button></div>`;
    $("#retryScan")?.addEventListener("click", runScan);
    return;
  }

  const rows = filteredPools();
  const w = state.win;
  const ts = state.screener?.scanned_at ? new Date(state.screener.scanned_at * 1000).toLocaleTimeString() : "--";
  $("#scanMeta").textContent = `${rows.length} shown · ${state.screener?.source || "idle"} · ${ts}`;

  if (!rows.length) {
    const title = state.mode === "asym"
      ? "Belum ada pool Asymmetrical yang lolos filter"
      : state.mode === "triggers"
        ? "Belum ada Trigger A / B / C aktif"
        : "Tidak ada pool yang cocok";
    const msg = state.mode === "asym"
      ? "Hanya pool dengan Fee/BinStep ≥ 1.8×, Fee Monopoly, TVL ≥ $15k, Vol 1h ≥ $8k, dan IL Cover ≤ 25m yang ditampilkan. Tahan modal dulu atau lihat semua pool."
      : "Tunggu momentum berikutnya atau klik ALL untuk melihat seluruh hasil scan.";
    root.innerHTML = `
      <div class="state-box">
        <h3>${esc(title)}</h3>
        <p>${esc(msg)}</p>
        <div class="state-acts">
          <button type="button" class="btn btn-go" id="emptyScanBtn">Scan Now</button>
          <button type="button" class="btn" id="resetFilterBtn">Inspect ALL Pools</button>
        </div>
      </div>`;
    $("#emptyScanBtn")?.addEventListener("click", runScan);
    $("#resetFilterBtn")?.addEventListener("click", () => {
      $("#qSearch").value = "";
      setMode("all");
    });
    return;
  }

  const volKey = `vol_${w}_usd`;
  const feeKey = `fees_${w}_usd`;
  const vtKey = `vol_tvl_${w}_pct`;

  const body = rows.map(r => {
    const sel = state.selectedPool === r.pool ? "selected" : "";
    const watched = state.watchlist.has(r.pool);
    const verdict = r.verdict || (r.asym_pass ? "OPEN" : "WAIT");
    const bestRatio = Math.max(Number(r.fee_binstep_ratio || 0), Number(r.effective_ratio || 0));
    const ratioCls = bestRatio >= 2.0 ? "pos" : bestRatio >= 1.8 ? "" : "neg";
    const ilCls = r.il_breakeven_grade === "FAST" ? "pos" : r.il_breakeven_grade === "MOD" ? "warn" : "neg";
    const trigBadge = r.entry_trigger && r.entry_trigger !== "NONE"
      ? `<span class="badge badge-OPEN">${esc(r.entry_trigger.replace("_", " "))}</span>`
      : "";
    const feeSub = r.effective_fee_pct != null
      ? `${Number(r.effective_fee_pct).toFixed(1)}% eff · +${Number(r.ev_edge_pct_per_cross).toFixed(1)}%`
      : `${r.base_fee_pct}% · ${fmtPct(r.ev_edge_pct_per_cross, true)}`;

    return `
      <tr class="${sel}" data-pool="${esc(r.pool)}">
        <td>
          <div class="pool-name">
            <button type="button" class="btn-ghost watch-btn ${watched ? "watched" : ""}" data-pool="${esc(r.pool)}" aria-label="Toggle watchlist">${watched ? "★" : "☆"}</button>
            <button type="button" class="pool-select">${esc(r.symbol)}/SOL</button>
            ${trigBadge}
          </div>
          <div class="pool-sub">${r.bin_step_bps}b · ${r.base_fee_pct}% · MC ${fmtUsd(r.mcap_usd)}</div>
        </td>
        ${!state.microColumns ? `
        <td class="r ${ratioCls}">
          <strong>${bestRatio.toFixed(2)}×</strong>
          <div class="pool-sub">${esc(feeSub)}</div>
        </td>
        <td class="r">
          <strong>${fmtUsd(r.near_bin3_tvl_usd ?? r.est_active_bin_tvl_usd)}</strong>
          <div class="pool-sub">${Number(r.your_share_pct || 0).toFixed(1)}% · TVL ${fmtUsd(r.tvl_usd)}</div>
        </td>
        <td class="r">
          <strong>${fmtUsd(r[volKey])}</strong>
          <div class="pool-sub">${fmtUsd(r[feeKey])} · ${Number(r[vtKey] || 0).toFixed(0)}% V/T</div>
        </td>
        <td class="r">
          <strong class="${ilCls}">${Number(r.il_breakeven_min || 999).toFixed(1)}m ${esc(r.il_breakeven_grade || "")}</strong>
          <div class="pool-sub">${Number(r.est_yield_1h_pct).toFixed(1)}%/h</div>
        </td>
        <td>
          <span class="badge badge-${esc(verdict)}">${esc(verdict)}</span>
          <div class="reason-line" title="${esc(r.verdict_summary || "")}">${esc(r.verdict_summary || "")}</div>
        </td>
        <td class="r">
          <button type="button" class="btn btn-go quick-farm-btn" data-pool="${esc(r.pool)}" data-sol="0.5">Zap 0.5</button>
        </td>
        ` : microCells(r)}
      </tr>`;
  }).join("");

  root.innerHTML = `
    <table>
      <thead>
        <tr>
          <th>Pool<small>bin step · fee · mcap</small></th>
          ${!state.microColumns ? `
          <th class="r">Edge<small>ratio · net/cross</small></th>
          <th class="r">Near ±3 TVL<small>share · pool TVL</small></th>
          <th class="r">Vol ${w.toUpperCase()}<small>fees · vol/TVL</small></th>
          <th class="r">IL Cover<small>est. yield / 1h</small></th>
          <th>Entry Check<small>verdict · reason</small></th>
          <th class="r">Zap<small>paper</small></th>` :
          microCols.map(([name, note]) => `<th class="r">${name}<small>${note}</small></th>`).join("")}
        </tr>
      </thead>
      <tbody>${body}</tbody>
    </table>`;

  for (const tr of root.querySelectorAll("tbody tr")) {
    tr.addEventListener("click", e => {
      if (e.target.closest(".watch-btn") || e.target.closest(".quick-farm-btn")) return;
      state.selectedPool = tr.dataset.pool;
      renderRadar();
      renderDetail();
      if (matchMedia("(max-width:1080px)").matches) $("#detailPane").scrollIntoView({ behavior: "smooth" });
    });
  }
  for (const wb of root.querySelectorAll(".watch-btn")) {
    wb.addEventListener("click", async e => {
      e.stopPropagation();
      const res = await apiJson("/api/watchlist/toggle", { method: "POST", body: JSON.stringify({ pool: wb.dataset.pool }) });
      state.watchlist = new Set(res.watchlist || []);
      renderTopBar();
      renderRadar();
    });
  }
  for (const qb of root.querySelectorAll(".quick-farm-btn")) {
    qb.addEventListener("click", async e => {
      e.stopPropagation();
      const poolObj = (state.screener?.pools || []).find(p => p.pool === qb.dataset.pool);
      if (poolObj) await quickStartPool(poolObj, Number(qb.dataset.sol || 0.5));
    });
  }
}

const DEPTH_REFRESH_MS = 30000;

function depthPane(pool) {
  const box = $("#depthBox");
  if (!box) return;
  const entry = state.depth[pool] || {};
  renderDepth(box, {
    data: entry.data, error: entry.error,
    size: Number($("#dSol")?.value) || 0.5, bins: Number($("#dBins")?.value) || 1,
    task: state.tasks.find(t => t.pool === pool && t.status !== "CLOSED"),
    picked: state.depthPick, onPick: offset => { state.depthPick = offset; },
  });
}

async function loadDepth(pool) {
  const entry = (state.depth[pool] ??= {});
  if (state.view !== "radar" || Date.now() - (entry.at || 0) < DEPTH_REFRESH_MS) return;
  entry.at = Date.now();  // On-chain reads cost RPC calls, so refresh slowly.
  try {
    entry.data = await apiJson(`/api/pool/${encodeURIComponent(pool)}/depth`);
    entry.error = null;
  } catch (e) {
    entry.data = null;
    entry.error = e.message;
  }
  if (state.selectedPool === pool) depthPane(pool);
}

/** Locked params for new tasks, or null when nothing is locked or the user opted out. */
const activeLock = () => (state.useLock ? state.arena?.strategy?.current : null) || null;

function renderDetail() {
  const pane = $("#detailPane");
  const visible = filteredPools();
  const allPools = state.screener?.pools || [];
  const poolObj = allPools.find(p => p.pool === state.selectedPool) || visible[0] || allPools[0];
  if (!poolObj) {
    pane.innerHTML = `<div class="state-box"><h3>No pool selected</h3><p>Run a scan to inspect asymmetrical 1-bin setups.</p></div>`;
    return;
  }
  state.selectedPool = poolObj.pool;
  const fcfg = state.settings?.farmer || {};
  const lim = { take_profit_pct: 20, stop_loss_pct: -10, trailing_stop_trigger_pct: 10, trailing_stop_drop_pct: 5, ...fcfg.default_limits };
  const lock = activeLock();
  const base = lock ? lock.params : { ...lim, bins: fcfg.default_bins || 1, start_sol: fcfg.default_start_sol || 0.5,
    rebalance_delay_sec: fcfg.rebalance_delay_sec ?? 6 };
  const bins = state.draftBins || base.bins;
  const startSol = state.draftSol || base.start_sol;
  const lockBlocks = lock ? state.arena.strategy.entry_blocks[poolObj.pool] || [] : [];
  const rangePct = (((1 + poolObj.bin_step_bps / 10000) ** bins - 1) * 100).toFixed(2);
  const bestRatio = Math.max(Number(poolObj.fee_binstep_ratio || 0), Number(poolObj.effective_ratio || 0));
  const ilCls = poolObj.il_breakeven_grade === "FAST" ? "pos" : poolObj.il_breakeven_grade === "MOD" ? "warn" : "neg";
  const verdict = poolObj.verdict || (poolObj.asym_pass ? "OPEN" : "WAIT");
  const watched = state.watchlist.has(poolObj.pool);
  const liveIssues = liveGateIssues(poolObj);
  const canLive = Boolean(state.status?.live_enabled && poolObj.passes_gates && !liveIssues.length);
  const shortAddr = `${poolObj.pool.slice(0, 5)}…${poolObj.pool.slice(-4)}`;
  const checklist = poolObj.checklist || [];

  pane.innerHTML = `
    <div class="dh">
      <div class="dh-title">
        <button type="button" class="btn-ghost ${watched ? "watched" : ""}" id="detailWatchBtn" aria-label="Toggle watchlist">${watched ? "★" : "☆"}</button>
        <h2>${esc(poolObj.symbol)}/SOL</h2>
        <span class="badge badge-${esc(verdict)}">${esc(verdict)}</span>
      </div>
      <button type="button" class="ext-link mono" id="copyPoolBtn" title="Copy pool address">${esc(shortAddr)}</button>
    </div>

    <div class="dh-links">
      <a class="ext-link" href="https://app.meteora.ag/dlmm/${encodeURIComponent(poolObj.pool)}" target="_blank" rel="noopener">Meteora ↗</a>
      <a class="ext-link" href="https://dexscreener.com/solana/${encodeURIComponent(poolObj.pool)}" target="_blank" rel="noopener">DexScreener ↗</a>
      ${poolObj.token_mint ? `<a class="ext-link" href="https://gmgn.ai/sol/token/${encodeURIComponent(poolObj.token_mint)}" target="_blank" rel="noopener">GMGN ↗</a>` : ""}
    </div>

    <div class="dstats">
      <div><span>Fee / Step</span><b class="${bestRatio >= 2.0 ? "pos" : ""}">${bestRatio.toFixed(2)}×</b></div>
      <div><span>IL Cover</span><b class="${ilCls}">${Number(poolObj.il_breakeven_min || 999).toFixed(1)}m</b></div>
      <div><span>Yield 1h</span><b class="pos">${Number(poolObj.est_yield_1h_pct).toFixed(1)}%</b></div>
      <div><span>Near ±3</span><b>${fmtUsd(poolObj.near_bin3_tvl_usd)}</b></div>
    </div>

    <div class="vbox ${esc(verdict)}">
      <div class="vbox-head">
        <span class="lv">${esc(verdict)}</span>
        <span class="vbox-sub">${esc(poolObj.verdict_summary || "")}</span>
      </div>
      <ul class="rs">
        ${checklist.map(c => `<li class="${esc(c.kind)}">${esc(c.text)}</li>`).join("")}
      </ul>
    </div>

    ${liveIssues.length ? `<div class="refusal"><b>Live mode locked · Paper ready</b><div>${esc(liveIssues.slice(0, 3).join(" · "))}</div></div>` : ""}

    <form class="launch-box" id="launchForm">
      <h3>Quick Start 1-Bin Farmer</h3>
      ${state.arena?.strategy?.current ? `<div class="lock-row">
        <span class="badge ${lock ? "badge-OPEN" : "badge-SKIP"}">${lock ? "LOCKED STRATEGY" : "LOCK NOT USED"} ${esc(state.arena.strategy.current.strategy_id)}</span>
        <button type="button" class="btn" id="lockToggle">${lock ? "Use my defaults" : "Use locked"}</button>
        ${lock ? `<span class="muted">Tested at ${lock.params.start_sol} SOL · ${lock.params.bins} bin. Other values start an untagged task.</span>` : ""}</div>` : ""}
      ${lockBlocks.length ? `<div class="refusal"><b>Outside the locked entry rules</b>${esc(lockBlocks.join(" · "))}</div>` : ""}
      <div class="preset-row" role="group" aria-label="SOL size presets">
        ${[0.25, 0.5, 1, 2].map(v => `<button type="button" class="pill-btn sol-preset ${Number(startSol) === v ? "on" : ""}" data-val="${v}">${v} SOL</button>`).join("")}
      </div>
      <div class="preset-bins" role="group" aria-label="Bin width presets">
        ${[1, 2, 3].map(b => `<button type="button" class="pill-btn bin-preset ${Number(bins) === b ? "on" : ""}" data-val="${b}">${b} Bin${b > 1 ? "s" : ""}</button>`).join("")}
      </div>
      <div class="plan-preview" id="planPreview">
        BID SOL under price: -${rangePct}% · Zero-swap ping-pong · Rent ~0.042 SOL
      </div>
      <label class="check-lbl">
        <input type="checkbox" id="dDryRun" checked ${canLive ? "" : "disabled"} />
        Dry-Run / Paper Mode ${canLive ? "(uncheck for LIVE)" : "(Live locked until verified)"}
      </label>
      <button id="launch" type="submit" class="btn btn-primary btn-block">Start paper task · ${startSol} SOL</button>
      <button type="button" class="btn btn-block" id="labFromRadar">Find the best bin in Coin Lab</button>

      <details class="adv-box">
        <summary>Custom Size &amp; Exit Guardrails <span class="mono muted">TP ${base.take_profit_pct ?? "off"}% · SL ${base.stop_loss_pct ?? "off"}%</span></summary>
        <div class="field-row">
          <div class="field"><label for="dSol">Custom SOL</label><input class="input" id="dSol" type="number" step="0.01" min="0.01" value="${startSol}" required /></div>
          <div class="field"><label for="dBins">Custom Bins (1-15)</label><input class="input" id="dBins" type="number" min="1" max="15" value="${bins}" required /></div>
        </div>
        <div class="field-row">
          <div class="field"><label for="dTp">Take Profit (%)</label><input class="input" id="dTp" type="number" step="any" value="${base.take_profit_pct ?? ""}" /></div>
          <div class="field"><label for="dSl">Stop Loss (%)</label><input class="input" id="dSl" type="number" step="any" value="${base.stop_loss_pct ?? ""}" /></div>
        </div>
        <div class="field-row">
          <div class="field"><label for="dTslTrig">TSL Trigger (%)</label><input class="input" id="dTslTrig" type="number" step="any" value="${base.trailing_stop_trigger_pct ?? ""}" /></div>
          <div class="field"><label for="dTslDrop">TSL Drop (%)</label><input class="input" id="dTslDrop" type="number" step="any" value="${base.trailing_stop_drop_pct ?? ""}" /></div>
        </div>
        <div class="field">
          <label for="dDelay">Anti-Whipsaw Delay (sec)</label>
          <input class="input" id="dDelay" type="number" min="0" max="600" value="${base.rebalance_delay_sec}" />
        </div>
      </details>
    </form>

    <div class="depth-box" id="depthBox"></div>

    <details class="adv-box">
      <summary>Microstructure Telemetry <span class="mono muted">${esc(poolObj.confidence || "est")}</span></summary>
      <div class="micro-grid">
        <div><div class="kv-k">Eff. Fee</div><div class="kv-v">${metric(poolObj.effective_fee_pct, "%", 3)}</div></div>
        <div><div class="kv-k">Support Wall</div><div class="kv-v">${metric(poolObj.support_wall_ratio, "×")}</div></div>
        <div><div class="kv-k">Bin-0 SOL Skew</div><div class="kv-v">${metric(poolObj.bin0_sol_share_pct, "%", 1)}</div></div>
        <div><div class="kv-k">Toxicity</div><div class="kv-v">${metric(poolObj.toxicity_score, "/100", 0)}</div></div>
        <div><div class="kv-k">Min Viable SOL</div><div class="kv-v">${metric(poolObj.min_viable_sol, "", 4)}</div></div>
        <div><div class="kv-k">Modeled Net EV/h</div><div class="kv-v">${metric(poolObj.modeled_net_ev_hr_pct, "%", 3)}</div></div>
      </div>
    </details>`;

  state.formDirty = false;
  depthPane(poolObj.pool);
  loadDepth(poolObj.pool);
  for (const f of pane.querySelectorAll("#launchForm .input")) f.addEventListener("input", () => { state.formDirty = true; });
  $("#labFromRadar").addEventListener("click", () => {
    switchView("lab");
    startLab(poolObj.pool, Number($("#dSol").value) || 0.5);
  });
  $("#lockToggle")?.addEventListener("click", () => {
    state.useLock = !state.useLock;
    state.draftBins = state.draftSol = null;
    renderDetail();
  });

  $("#detailWatchBtn")?.addEventListener("click", async () => {
    const res = await apiJson("/api/watchlist/toggle", { method: "POST", body: JSON.stringify({ pool: poolObj.pool }) });
    state.watchlist = new Set(res.watchlist || []);
    renderTopBar();
    renderRadar();
    renderDetail();
  });

  $("#copyPoolBtn")?.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(poolObj.pool); toast("Pool address copied"); }
    catch { toast(poolObj.pool); }
  });

  const syncLaunchBtn = () => {
    const paper = $("#dDryRun").checked;
    const s = $("#dSol").value || "0.5";
    $("#launch").className = "btn btn-block " + (paper ? "btn-primary" : "btn-danger");
    $("#launch").textContent = paper ? `Start paper task · ${s} SOL` : `Start LIVE task · ${s} SOL`;
  };

  for (const b of pane.querySelectorAll(".sol-preset")) {
    b.addEventListener("click", () => {
      state.draftSol = Number(b.dataset.val);
      $("#dSol").value = String(state.draftSol);
      for (const x of pane.querySelectorAll(".sol-preset")) x.classList.toggle("on", x === b);
      syncLaunchBtn();
      depthPane(poolObj.pool);
    });
  }
  for (const b of pane.querySelectorAll(".bin-preset")) {
    b.addEventListener("click", () => {
      state.draftBins = Number(b.dataset.val);
      $("#dBins").value = String(state.draftBins);
      for (const x of pane.querySelectorAll(".bin-preset")) x.classList.toggle("on", x === b);
      const rp = (((1 + poolObj.bin_step_bps / 10000) ** state.draftBins - 1) * 100).toFixed(2);
      $("#planPreview").textContent = `BID SOL under price: -${rp}% · Zero-swap ping-pong · Rent ~0.042 SOL`;
      depthPane(poolObj.pool);
    });
  }
  $("#dSol")?.addEventListener("input", () => {
    state.draftSol = Number($("#dSol").value || 0.5);
    syncLaunchBtn();
    depthPane(poolObj.pool);
  });
  $("#dBins")?.addEventListener("input", () => {
    state.draftBins = Math.max(1, Math.min(15, Number($("#dBins").value || 1)));
    const rp = (((1 + poolObj.bin_step_bps / 10000) ** state.draftBins - 1) * 100).toFixed(2);
    $("#planPreview").textContent = `BID SOL under price: -${rp}% · Zero-swap ping-pong · Rent ~0.042 SOL`;
  });
  $("#dDryRun")?.addEventListener("change", syncLaunchBtn);

  $("#launchForm")?.addEventListener("submit", async e => {
    e.preventDefault();
    const read = sel => ($(sel).value === "" ? null : Number($(sel).value));
    const chosen = {
      bins: Number($("#dBins").value || 1),
      rebalance_delay_sec: Number($("#dDelay").value || 0),
      take_profit_pct: read("#dTp"), stop_loss_pct: read("#dSl"),
      trailing_stop_trigger_pct: read("#dTslTrig"), trailing_stop_drop_pct: read("#dTslDrop"),
    };
    const startSol = Number($("#dSol").value || 0.5);
    // Only the tested settings, size included, may carry the locked strategy's name.
    const exact = lock && Object.entries({ ...chosen, start_sol: startSol }).every(([k, v]) => v === (lock.params[k] ?? null));
    const locked = lock ? {
      ...(exact ? { strategy_id: lock.strategy_id } : {}),
      min_oos_bins: lock.params.min_oos_bins, max_consecutive_down_flips: lock.params.max_consecutive_down_flips,
      max_hold_hours: lock.params.max_hold_hours, crowding_drop_pct: lock.params.crowding_drop_pct,
    } : {};
    const { bins: binCount, rebalance_delay_sec, ...limits } = chosen;
    try {
      await apiJson("/api/tasks/create", {
        method: "POST",
        body: JSON.stringify({
          pool: poolObj.pool,
          symbol: poolObj.symbol,
          token_mint: poolObj.token_mint,
          bin_step_bps: poolObj.bin_step_bps,
          base_fee_pct: poolObj.base_fee_pct,
          bins: binCount,
          start_sol: startSol,
          rebalance_delay_sec,
          dry_run: $("#dDryRun").checked,
          limits,
          ...locked,
        }),
      });
      state.formDirty = false;
      toast(`Started 1-Bin Farmer on ${poolObj.symbol}/SOL`);
      switchView("farmer");
      await refreshAll();
    } catch (err) {
      toast(err.message);
    }
  });
}

function renderBinViz(task) {
  const bars = [];
  for (let offset = -5; offset <= 5; offset++) {
    const binId = task.active_bin_id + offset;
    const isActive = offset === 0;
    const inRange = binId >= task.lower_bin_id && binId <= task.upper_bin_id;
    let cls = "bin-bar";
    if (inRange) cls += task.side === "BID_SOL" ? " ours-bid" : " ours-ask";
    else if (isActive) cls += " active";
    bars.push(`<div class="${cls}" title="Bin ${binId}${isActive ? " (Active)" : ""}"></div>`);
  }
  return `<div class="bin-viz">${bars.join("")}</div>`;
}

function renderFarmer() {
  const root = $("#farmerRoot");
  const showClosed = $("#showClosed").checked;
  const rows = state.tasks.filter(t => showClosed || t.status !== "CLOSED");

  if (!rows.length) {
    root.innerHTML = `<div class="state-box"><h3>No active 1-bin tasks</h3><p>Click 0.5 SOL or 1 SOL on any pool in Asymmetrical Radar to start farming.</p><button type="button" class="btn btn-primary" id="goRadarBtn">Open Radar</button></div>`;
    $("#goRadarBtn")?.addEventListener("click", () => switchView("radar"));
    return;
  }

  root.innerHTML = `<div class="task-list">${rows.map(t => {
    const closed = t.status === "CLOSED";
    const actionable = !closed && t.status !== "requires_attention";
    const running = t.status === "RUNNING";
    const sideBadge = t.side === "BID_SOL"
      ? `<span class="badge badge-bid">${t.bins} bin · SOL ↓</span>`
      : `<span class="badge badge-ask">${t.bins} bin · TOK ↑</span>`;
    const pnlCls = t.pnl_sol > 0 ? "pos" : t.pnl_sol < 0 ? "neg" : "";
    const tokCls = t.token_delta_pct >= 0 ? "pos" : "neg";
    const lastEv = (t.events || [])[0];
    return `
      <article class="task-row">
        <div class="task-head">
          <div class="task-title">
            <strong>#${esc(t.task_id)} ${esc(t.symbol)}/SOL</strong>
            <span class="badge ${running ? "badge-bid" : closed ? "badge-SKIP" : "badge-ask"}">${esc(t.status)}</span>
            ${sideBadge}
            <span class="badge ${t.dry_run ? "badge-info" : "badge-danger"}">${t.dry_run ? "PAPER" : "LIVE REAL SOL"}</span>
            ${t.in_flight ? '<span class="badge badge-CAREFUL">TX IN FLIGHT</span>' : ""}
            ${t.strategy_id ? `<span class="badge badge-OPEN">${esc(t.strategy_id)}</span>` : ""}
            ${t.simulated ? '<span class="badge badge-SKIP">SIMULATED</span>' : ""}
            <span class="muted mono">${t.bin_step_bps}bps/${t.base_fee_pct}% (${t.range_pct}%)</span>
          </div>
          <div class="task-actions">
            ${running && t.dry_run ? `<button type="button" class="btn btn-go act-sim" data-id="${esc(t.task_id)}">Sim Ping-Pong</button>` : ""}
            ${actionable ? `<button type="button" class="btn act-topup" data-id="${esc(t.task_id)}">+ SOL</button>` : ""}
            ${actionable ? `<button type="button" class="btn act-toggle" data-id="${esc(t.task_id)}" data-run="${running}">${running ? "Pause" : "Resume"}</button>` : ""}
            ${actionable ? `<button type="button" class="btn btn-danger act-close" data-id="${esc(t.task_id)}">Close</button>` : ""}
          </div>
        </div>
        ${t.crowding_exit ? '<strong class="warn">Crowding exit triggered</strong>' : ""}
        ${renderBinViz(t)}
        <div class="muted mono">Bin share ${metric(t.initial_bin_share_pct, "%")} → ${metric(t.current_bin_share_pct, "%")} · Rent locked ${metric(t.rent_locked_sol, " SOL", 5)}</div>
        <div class="task-grid">
          <div><div class="kv-k">Net PnL</div><div class="metric-val ${pnlCls}">${fmtSol(t.pnl_sol, true)} SOL (${fmtPct(t.pnl_pct, true)})</div></div>
          <div><div class="kv-k">Stacked Liq</div><div class="metric-val">${Number(t.liquidity_sol_eq).toFixed(4)} <span class="muted">/ ${Number(t.initial_sol).toFixed(3)}</span></div></div>
          <div><div class="kv-k">Fees Stacked</div><div class="metric-val pos">${Number(t.fees_earned_sol).toFixed(4)} SOL</div></div>
          <div><div class="kv-k">Token Δ · Flips</div><div class="metric-val"><span class="${tokCls}">${fmtPct(t.token_delta_pct, true)}</span> · ${t.rebalance_count}x</div></div>
        </div>
        <div class="task-foot">
          <span class="mono">TP ${t.take_profit_pct ?? "--"}% · SL ${t.stop_loss_pct ?? "--"}% · TSL ${t.trailing_stop_drop_pct ?? "--"}%@${t.trailing_stop_trigger_pct ?? "--"}% · Gas ${Number(t.tx_costs_sol).toFixed(5)}</span>
          <span>${lastEv ? esc(lastEv.msg) : ""}</span>
        </div>
      </article>`;
  }).join("")}</div>`;

  for (const b of root.querySelectorAll(".act-sim")) {
    b.addEventListener("click", async () => {
      const r = await apiJson(`/api/tasks/${b.dataset.id}/simulate`, { method: "POST", body: JSON.stringify({ direction: "pingpong" }) });
      toast(`Cycle: ${r.action}`);
      await refreshAll();
    });
  }
  for (const b of root.querySelectorAll(".act-topup")) {
    b.addEventListener("click", async () => {
      const amt = window.prompt("Top-up SOL (min 0.01):", "0.25");
      if (!amt) return;
      await apiJson(`/api/tasks/${b.dataset.id}/topup`, { method: "POST", body: JSON.stringify({ amount_sol: Number(amt) }) });
      toast(`Queued +${amt} SOL`);
      await refreshAll();
    });
  }
  for (const b of root.querySelectorAll(".act-toggle")) {
    b.addEventListener("click", async () => {
      const act = b.dataset.run === "true" ? "pause" : "resume";
      await apiJson(`/api/tasks/${b.dataset.id}/${act}`, { method: "POST" });
      toast(`Task ${act}d`);
      await refreshAll();
    });
  }
  for (const b of root.querySelectorAll(".act-close")) {
    b.addEventListener("click", async () => {
      await apiJson(`/api/tasks/${b.dataset.id}/close`, { method: "POST", body: JSON.stringify({ reason: "Manual close" }) });
      toast("Task closed & logged to Journal");
      await refreshAll();
    });
  }
}

function sparkSvg(curve) {
  if (!curve || curve.length < 2) return "";
  const min = Math.min(...curve);
  const max = Math.max(...curve);
  const span = Math.max(max - min, 0.0001);
  const pts = curve.map((v, i) => {
    const x = ((i / (curve.length - 1)) * 100).toFixed(1);
    const y = (32 - ((v - min) / span) * 28).toFixed(1);
    return `${x},${y}`;
  }).join(" ");
  const color = curve[curve.length - 1] >= curve[0] ? "var(--green)" : "var(--red)";
  return `<svg class="spark-svg" viewBox="0 0 100 36" preserveAspectRatio="none"><polyline fill="none" stroke="${color}" stroke-width="1.8" points="${pts}" /></svg>`;
}

function renderBacktest() {
  const root = $("#btRoot");
  const bt = state.backtest;
  if (!bt) {
    root.innerHTML = `<div class="skel"></div><div class="skel"></div>`;
    return;
  }
  const rows = (bt.summaries || []).map(s => `
    <tr>
      <td><strong>${esc(s.label)}</strong></td>
      <td class="r">${esc(s.win_regimes)}</td>
      <td class="r ${s.avg_pnl_pct >= 0 ? "pos" : "neg"}"><strong>${fmtPct(s.avg_pnl_pct, true)}</strong></td>
      <td class="r ${s.loro_ex_best_pct >= 0 ? "pos" : "neg"}">${fmtPct(s.loro_ex_best_pct, true)}</td>
      <td class="r warn">${Number(s.worst_dd_pct).toFixed(2)}%</td>
      <td class="r">${Number(s.avg_swap_tax_sol).toFixed(4)}</td>
    </tr>`).join("");

  const cards = (bt.optimal_regime_runs || []).map(r => `
    <div class="regime-item">
      <div class="regime-name">${esc(r.regime.replace(/_/g, " "))}</div>
      <div class="metric-val ${r.pnl_pct >= 0 ? "pos" : "neg"}">${fmtPct(r.pnl_pct, true)}</div>
      ${sparkSvg(r.equity_curve)}
      <div class="pool-sub">Fees ${Number(r.fees_earned_sol).toFixed(3)} · ${r.rebalance_count} flips</div>
      <div class="pool-sub">${esc(r.close_reason)}</div>
    </div>`).join("");

  root.innerHTML = `
    <div class="tablewrap">
      <table>
        <thead>
          <tr>
            <th>Strategy / Exit Rule</th>
            <th class="r">Win</th>
            <th class="r">Avg PnL</th>
            <th class="r">LORO Ex-Best</th>
            <th class="r">Max DD</th>
            <th class="r">Swap/Tax SOL</th>
          </tr>
        </thead>
        <tbody>${rows}</tbody>
      </table>
    </div>
    <div class="regime-grid">${cards}</div>`;
}

function renderJournal() {
  const root = $("#journalRoot");
  const s = state.journal?.summary || {};
  const entries = state.journal?.entries || [];
  const line = (name, x = {}) => `${name}: ${x.total_tasks || 0} closed · Win ${Number(x.win_rate_pct || 0).toFixed(1)}% · Net ${fmtSol(x.total_pnl_sol, true)} SOL`;
  $("#journalSummary").textContent = `${line("LIVE REAL SOL", s.live)} | ${line("PAPER", s.paper)}`;

  if (!entries.length) {
    root.innerHTML = `<div class="state-box"><h3>No closed tasks yet</h3><p>Close a Paper or Live task to log True Net PnL here.</p></div>`;
    return;
  }

  root.innerHTML = `
    <table>
      <thead>
        <tr><th>Pool</th><th class="r">Initial</th><th class="r">Fees</th><th class="r">Net PnL</th><th class="r">Flips</th><th>Exit Reason</th></tr>
      </thead>
      <tbody>
        ${entries.map(e => `
          <tr>
            <td><strong>${esc(e.symbol)}/SOL</strong> <span class="badge">${e.bins}b · ${e.dry_run ? "PAPER" : "LIVE REAL SOL"}${e.simulated ? " · SIMULATED" : ""}</span></td>
            <td class="r">${Number(e.initial_sol).toFixed(3)}</td>
            <td class="r pos">${Number(e.fees_sol).toFixed(4)}</td>
            <td class="r ${e.pnl_sol >= 0 ? "pos" : "neg"}"><strong>${fmtSol(e.pnl_sol, true)}</strong> (${fmtPct(e.pnl_pct, true)})</td>
            <td class="r">${e.rebalance_count}x</td>
            <td>${esc(e.close_reason)}</td>
          </tr>`).join("")}
      </tbody>
    </table>`;
}

function renderFeed() {
  const list = $("#actList");
  if (!state.feed.length) {
    list.innerHTML = `<div class="act-row"><span class="muted">No events yet</span></div>`;
    return;
  }
  list.innerHTML = state.feed.slice(0, 15).map(ev => `
    <div class="act-row">
      <span><span class="badge">${esc(ev.kind)}</span> ${esc(ev.msg)}</span>
      <span class="muted mono">${new Date(ev.ts * 1000).toLocaleTimeString()}</span>
    </div>`).join("");
}

function hydrateSettings() {
  const c = state.settings;
  if (!c || $("#settingsModal").open) return;
  $("#sMinRatio").value = c.screener?.min_fee_binstep_ratio ?? 1.8;
  $("#sMinFee").value = c.screener?.min_base_fee_pct ?? 1.0;
  $("#sMinMc").value = c.screener?.min_mcap_usd ?? 400000;
  $("#sMinVol1h").value = c.screener?.min_vol_1h_usd ?? 8000;
  $("#fBins").value = c.farmer?.default_bins ?? 1;
  $("#fStartSol").value = c.farmer?.default_start_sol ?? 0.5;
  $("#fDelay").value = c.farmer?.rebalance_delay_sec ?? 6;
  $("#fDownCut").value = c.farmer?.max_consecutive_down_flips ?? 5;
  $("#fJupSlip").value = c.farmer?.jupiter_slippage_pct ?? 3.0;
  $("#fPrio").value = c.farmer?.meteora_priority_fee_sol ?? 0.00001;
  $("#recordTape").checked = Boolean(c.recorder?.enabled);
  $("#crowdEnabled").checked = Boolean(c.microstructure?.crowding_exit_enabled);
  $("#crowdDrop").value = c.microstructure?.crowding_drop_pct ?? 50;
  $("#fAutoEnabled").checked = Boolean(c.auto_spawn?.enabled);
  $("#fSellOnClose").checked = Boolean(c.farmer?.jupiter_sell_on_close ?? true);
}

async function runScan() {
  state.loading = true;
  state.error = null;
  renderRadar();
  try {
    state.screener = await apiJson("/api/screener/scan", { method: "POST", body: JSON.stringify({ inspect_onchain: true }) });
    state.loading = false;
    await refreshAll();
    toast("Screener refreshed");
  } catch (e) {
    state.loading = false;
    state.error = e.message;
    renderRadar();
  }
}

async function runBacktest() {
  state.backtest = null;
  renderBacktest();
  try {
    state.backtest = await apiJson("/api/backtest", {
      method: "POST",
      body: JSON.stringify({
        bin_step_bps: Number($("#btBinStep").value || 100),
        base_fee_pct: Number($("#btFee").value || 2.0),
        bins: Number($("#btBins").value || 1),
        initial_sol: Number($("#btSol").value || 1.0),
        token_tax_pct: Number($("#btTax").value || 0),
      }),
    });
    renderBacktest();
  } catch (e) {
    toast(e.message);
  }
}

async function refreshAll() {
  try {
    const [st, sc, tk, jn, cfg, wl, fd, ar, lab, study, backlog] = await Promise.all([
      apiJson("/api/status"),
      apiJson("/api/screener"),
      apiJson("/api/tasks?all=1"),
      apiJson("/api/journal"),
      apiJson("/api/settings"),
      apiJson("/api/watchlist"),
      apiJson("/api/feed"),
      apiJson("/api/arena").catch(() => state.arena),
      apiJson("/api/lab").catch(() => null),
      apiJson("/api/study").catch(() => null),
      loadBacklog(),
    ]);
    state.status = st;
    state.screener = sc;
    state.tasks = tk.tasks || [];
    state.journal = jn;
    state.settings = cfg.settings;
    state.settingsError = cfg.error;
    state.arena = ar;
    state.watchlist = new Set(wl.watchlist || []);
    state.feed = fd.feed || [];
    state.loading = false;
    state.error = null;
    renderTopBar();
    renderRadar();
    // Keep half-typed launch values. Depth still refreshes underneath.
    if (state.formDirty || document.activeElement?.id === "depthPick") loadDepth(state.selectedPool);
    else renderDetail();
    renderFarmer();
    renderArena(state.arena);
    renderLab(lab, sc.pools || []);
    renderStudy(study);
    renderBacklog(backlog, sc.pools || []);
    renderJournal();
    renderFeed();
    hydrateSettings();
  } catch (e) {
    if (!e.reported) reportClient(`Refresh failed: ${e.message}`, String(e.stack || "").split("\n")[1] || "");
    state.loading = false;
    state.error = e.message;
    renderRadar();
  }
}

// Event listeners
for (const b of $$(".topnav .tab, .bottomnav button")) {
  b.addEventListener("click", () => switchView(b.dataset.view));
}
for (const b of $$("#modeSeg button")) {
  b.addEventListener("click", () => setMode(b.dataset.m));
}
for (const b of $$("#winSeg button")) {
  b.addEventListener("click", () => {
    state.win = b.dataset.w;
    for (const x of $$("#winSeg button")) x.classList.toggle("on", x === b);
    renderRadar();
  });
}

$("#columnToggle").addEventListener("click", () => {
  state.microColumns = !state.microColumns;
  $("#columnToggle").setAttribute("aria-pressed", String(state.microColumns));
  $("#columnToggle").textContent = state.microColumns ? "Trader view" : "Microstructure";
  renderRadar();
});

$("#qSearch").addEventListener("input", renderRadar);
$("#minRatioFilter").addEventListener("change", renderRadar);
$("#showClosed").addEventListener("change", renderFarmer);
$("#btnQuickScan").addEventListener("click", runScan);
$("#btnBacklog").addEventListener("click", () => switchView("backlog"));
$("#btnFeed").addEventListener("click", () => $("#actPanel").classList.toggle("hidden"));
$("#closeFeedBtn").addEventListener("click", () => $("#actPanel").classList.add("hidden"));
$("#btnSettings").addEventListener("click", () => $("#settingsModal").showModal());
$("#closeSettingsBtn").addEventListener("click", () => $("#settingsModal").close());

$("#btForm").addEventListener("submit", e => { e.preventDefault(); runBacktest(); });

$("#stressTest")?.addEventListener("click", async () => {
  $("#stressOutput").textContent = "Running synthetic 5-mint LOTO stress…";
  try {
    const res = await apiJson("/api/backtest", { method: "POST", body: JSON.stringify({ mode: "stress" }) });
    const wf = res.walk_forward || {};
    $("#stressOutput").textContent = `Synthetic · ${res.validation_status} · ${Object.keys(res.loto || {}).length} mints · P95 DD ${metric(wf.p95_drawdown_pct, "%")} · P99 DD ${metric(wf.p99_drawdown_pct, "%")}`;
  } catch (e) {
    $("#stressOutput").textContent = e.message;
  }
});

$("#settingsForm").addEventListener("submit", async e => {
  e.preventDefault();
  try {
    await apiJson("/api/settings", {
      method: "POST",
      body: JSON.stringify({
        screener: {
          min_fee_binstep_ratio: Number($("#sMinRatio").value),
          min_base_fee_pct: Number($("#sMinFee").value),
          min_mcap_usd: Number($("#sMinMc").value),
          min_vol_1h_usd: Number($("#sMinVol1h").value),
        },
        farmer: {
          default_bins: Number($("#fBins").value),
          default_start_sol: Number($("#fStartSol").value),
          rebalance_delay_sec: Number($("#fDelay").value),
          max_consecutive_down_flips: Number($("#fDownCut").value),
          jupiter_slippage_pct: Number($("#fJupSlip").value),
          meteora_priority_fee_sol: Number($("#fPrio").value),
          jupiter_sell_on_close: $("#fSellOnClose").checked,
        },
        recorder: { enabled: $("#recordTape").checked },
        microstructure: {
          crowding_exit_enabled: $("#crowdEnabled").checked,
          crowding_drop_pct: Number($("#crowdDrop").value),
        },
        auto_spawn: { enabled: $("#fAutoEnabled").checked },
      }),
    });
    $("#settingsModal").close();
    toast("Settings saved");
    await refreshAll();
  } catch (err) {
    toast(err.message);
  }
});

$("#btnResetSettings").addEventListener("click", async () => {
  await apiJson("/api/settings/reset", { method: "POST" });
  toast("Settings reset");
  await refreshAll();
});

window.addEventListener("keydown", e => {
  if (e.target.matches("input,select,textarea")) return;
  if (e.key === "/") { e.preventDefault(); $("#qSearch").focus(); }
  if (e.key === "1") switchView("radar");
  if (e.key === "2") switchView("farmer");
  if (e.key === "3") switchView("backtest");
  if (e.key === "4") switchView("journal");
  if (e.key === "5") switchView("arena");
  if (e.key === "6") switchView("lab");
  if (e.key === "7") switchView("backlog");
  if (e.key === "Escape") $("#actPanel").classList.add("hidden");
});

initArena({ api: apiJson, notify: toast, refresh: refreshAll });
initStudy({ api: apiJson, notify: toast, refresh: refreshAll });
initLab({ api: apiJson, notify: toast, refresh: refreshAll });
initBacklog({ api: apiJson, notify: toast, refresh: refreshAll, currentView: () => state.view, previousView: () => state.previousView || "" });
refreshAll();
setInterval(() => { if (!document.hidden) refreshAll(); }, 10000);

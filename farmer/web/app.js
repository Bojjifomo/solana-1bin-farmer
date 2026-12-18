const state = {
  tab: "radar",
  status: null,
  screener: null,
  tasks: [],
  journal: null,
  settings: null,
  loadingRadar: true,
  radarError: null,
};

const $ = sel => document.querySelector(sel);
const $$ = sel => Array.from(document.querySelectorAll(sel));

function toast(msg) {
  const el = $("#toast");
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { el.hidden = true; }, 3200);
}

async function apiJson(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok || data.ok === false) {
    throw new Error(data.error || `HTTP ${res.status}`);
  }
  return data;
}

function fmtUsd(v) {
  const n = Number(v || 0);
  if (n >= 1e6) return `$${(n / 1e6).toFixed(2)}M`;
  if (n >= 1e3) return `$${(n / 1e3).toFixed(1)}K`;
  return `$${n.toFixed(0)}`;
}

function fmtSol(v, signed = false) {
  const n = Number(v || 0);
  const s = signed && n >= 0 ? "+" : "";
  return `${s}${n.toFixed(4)} SOL`;
}

function fmtPct(v, signed = false) {
  const n = Number(v || 0);
  const s = signed && n >= 0 ? "+" : "";
  return `${s}${n.toFixed(2)}%`;
}

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function switchTab(name) {
  state.tab = name;
  for (const btn of $$(".tab-btn")) {
    btn.setAttribute("aria-selected", String(btn.dataset.tab === name));
  }
  for (const sec of $$("main > section.panel")) {
    sec.hidden = sec.id !== `panel-${name}`;
  }
}

function renderStatus() {
  const st = state.status;
  if (!st) return;
  $("#versionTag").textContent = `v${st.version}`;

  const r = st.regime || { yield: "--", activity: "--", trend: "--" };
  const yEl = $("#regimeYield");
  yEl.textContent = `Yield: ${r.yield}`;
  yEl.className = `pill ${r.yield === "High" ? "pill-bid" : r.yield === "Medium" ? "pill-ask" : ""}`;

  const aEl = $("#regimeActivity");
  aEl.textContent = `Activity: ${r.activity}`;
  aEl.className = `pill ${aEl.textContent.includes("High") ? "pill-bid" : ""}`;

  const tEl = $("#regimeTrend");
  tEl.textContent = `Trend: ${r.trend}`;
  tEl.className = `pill ${r.trend === "Choppy" ? "pill-bid" : r.trend === "Falling" ? "pill-danger" : "pill-info"}`;

  const wEl = $("#walletPill");
  if (st.wallet?.configured && st.wallet?.pubkey) {
    const pk = st.wallet.pubkey;
    wEl.textContent = `${pk.slice(0, 4)}..${pk.slice(-4)} · ${Number(st.wallet.balanceSol || 0).toFixed(2)} SOL`;
    wEl.className = "pill pill-bid";
  } else {
    wEl.textContent = st.offline ? "Mode: Offline Paper" : "Wallet: Paper Only";
    wEl.className = "pill pill-info";
  }

  // Hero portfolio rollup
  const active = state.tasks.filter(t => t.status !== "CLOSED");
  const totalPnl = active.reduce((a, t) => a + Number(t.pnl_sol || 0), 0);
  const totalFees = active.reduce((a, t) => a + Number(t.fees_earned_sol || 0), 0);
  const deployed = active.reduce((a, t) => a + Number(t.initial_sol || 0), 0);
  const liq = active.reduce((a, t) => a + Number(t.liquidity_sol_eq || 0), 0);
  const rebs = active.reduce((a, t) => a + Number(t.rebalance_count || 0), 0);

  const heroEl = $("#heroPnl");
  heroEl.textContent = fmtSol(totalPnl, true);
  heroEl.className = `hero-pnl ${totalPnl > 0 ? "pos" : totalPnl < 0 ? "neg" : ""}`;
  $("#heroSub").textContent = `${active.length} active task${active.length === 1 ? "" : "s"} · ${totalFees.toFixed(4)} SOL fees stacked`;
  $("#statDeployed").textContent = deployed.toFixed(3);
  $("#statLiquidity").textContent = liq.toFixed(3);
  $("#statRebalances").textContent = String(rebs);
  $("#taskCountBadge").textContent = String(active.length);

  if (state.journal?.summary) {
    $("#statWinRate").textContent = `${Number(state.journal.summary.win_rate_pct || 0).toFixed(1)}%`;
  }
}

function renderRadar() {
  const box = $("#radarContainer");
  if (state.loadingRadar) {
    box.innerHTML = `<div class="skeleton-row"></div><div class="skeleton-row"></div><div class="skeleton-row"></div>`;
    return;
  }
  if (state.radarError) {
    box.innerHTML = `
      <div class="state-box">
        <h3>Screener scan failed</h3>
        <p>${esc(state.radarError)}</p>
        <button type="button" class="btn btn-primary" id="retryRadarBtn">Retry Scan</button>
      </div>`;
    $("#retryRadarBtn")?.addEventListener("click", () => runScan());
    return;
  }

  const q = ($("#searchPool").value || "").trim().toLowerCase();
  const onlyPass = $("#onlyPassing").checked;
  const rows = (state.screener?.pools || []).filter(r => {
    if (onlyPass && !r.passes_gates) return false;
    if (q && !r.symbol.toLowerCase().includes(q) && !r.pool.toLowerCase().includes(q)) return false;
    return true;
  });

  const ts = state.screener?.scanned_at ? new Date(state.screener.scanned_at * 1000).toLocaleTimeString() : "--";
  $("#scanMeta").textContent = `${rows.length} pools · source: ${state.screener?.source || "idle"} · updated ${ts}`;

  if (!rows.length) {
    box.innerHTML = `
      <div class="state-box">
        <h3>No matching pools</h3>
        <p>Relax the search filter or run a fresh Meteora scan.</p>
        <button type="button" class="btn btn-primary" id="emptyScanBtn">Scan Pools</button>
      </div>`;
    $("#emptyScanBtn")?.addEventListener("click", () => runScan());
    return;
  }

  const tbody = rows.map(r => {
    const tierCls = r.tier === "A+" ? "pill-bid" : r.tier === "A" ? "pill-info" : r.tier === "B" ? "pill-ask" : "";
    const taxBadge = r.tax_pct > 0 ? `<span class="pill pill-ask">Tax ${r.tax_pct}%</span>` : "";
    const ratioCls = r.fee_binstep_ratio >= 1.5 ? "pos" : r.fee_binstep_ratio >= 1.0 ? "" : "neg";
    return `
      <tr>
        <td>
          <div class="pool-main">${esc(r.symbol)}/SOL <span class="pill ${tierCls}">${esc(r.tier)} · ${r.score}</span> ${taxBadge}</div>
          <div class="pool-sub">${r.bin_step_bps} bps · ${r.base_fee_pct}% fee · MC ${fmtUsd(r.mcap_usd)}</div>
        </td>
        <td class="${ratioCls}"><strong>${Number(r.fee_binstep_ratio).toFixed(2)}x</strong><div class="pool-sub">edge ${fmtPct(r.ev_edge_pct_per_cross, true)}</div></td>
        <td>
          <strong>${fmtUsd(r.est_active_bin_tvl_usd)}</strong>
          <div class="pool-sub">Pool ${fmtUsd(r.tvl_usd)} · share ${r.your_share_pct}%</div>
        </td>
        <td>
          <strong>${fmtUsd(r.vol_5m_usd)}</strong>
          <div class="pool-sub">${r.vol_tvl_5m_pct}% V/T · ${fmtUsd(r.fees_5m_usd)} fee</div>
        </td>
        <td>
          <strong>${fmtUsd(r.vol_1h_usd)}</strong>
          <div class="pool-sub">${r.vol_tvl_1h_pct}% V/T · ${fmtUsd(r.fees_1h_usd)} fee</div>
        </td>
        <td>
          <strong class="${r.est_yield_1h_pct >= 5 ? "pos" : ""}">${Number(r.est_yield_1h_pct).toFixed(1)}%/h</strong>
          <div class="pool-sub">5m ${Number(r.est_yield_5m_pct).toFixed(2)}%</div>
        </td>
        <td>
          <button type="button" class="btn btn-primary btn-sm open-farmer-btn" data-pool="${esc(r.pool)}">Farm 1-Bin</button>
        </td>
      </tr>`;
  }).join("");

  box.innerHTML = `
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Pool & Score</th>
            <th>Fee / BinStep</th>
            <th>Active Bin TVL</th>
            <th>5m Vol / Fees</th>
            <th>1h Vol / Fees</th>
            <th>Est. Yield</th>
            <th>Action</th>
          </tr>
        </thead>
        <tbody>${tbody}</tbody>
      </table>
    </div>`;

  for (const btn of box.querySelectorAll(".open-farmer-btn")) {
    btn.addEventListener("click", () => {
      const row = (state.screener?.pools || []).find(x => x.pool === btn.dataset.pool);
      openCreateModal(row);
    });
  }
}

function renderBinViz(task) {
  // 9 slots centered on active_bin_id (-4 .. +4)
  const bars = [];
  for (let offset = -4; offset <= 4; offset++) {
    const binId = task.active_bin_id + offset;
    const isActive = offset === 0;
    const inRange = binId >= task.lower_bin_id && binId <= task.upper_bin_id;
    let cls = "bin-bar";
    if (inRange) cls += task.side === "BID_SOL" ? " ours-bid" : " ours-ask";
    else if (isActive) cls += " active";
    bars.push(`<div class="${cls}" title="Bin ${binId}${isActive ? " (Active)" : ""}"></div>`);
  }
  return `<div class="bin-viz" aria-label="Bin range visualizer">${bars.join("")}</div>`;
}

function renderTasks() {
  const box = $("#tasksContainer");
  const showClosed = $("#showClosedTasks").checked;
  const rows = state.tasks.filter(t => showClosed || t.status !== "CLOSED");

  if (!rows.length) {
    box.innerHTML = `
      <div class="state-box">
        <h3>No active 1-bin tasks</h3>
        <p>Pick a high Fee/BinStep pool from Active-Bin Radar to launch a Dry-Run or Live task.</p>
        <button type="button" class="btn btn-primary" id="emptyGoRadar">Open Radar</button>
      </div>`;
    $("#emptyGoRadar")?.addEventListener("click", () => switchTab("radar"));
    return;
  }

  box.innerHTML = `<div class="task-list">${rows.map(t => {
    const isClosed = t.status === "CLOSED";
    const isRunning = t.status === "RUNNING";
    const sidePill = t.side === "BID_SOL"
      ? `<span class="pill pill-bid">${t.bins} bin · SOL ↓</span>`
      : `<span class="pill pill-ask">${t.bins} bin · TOK ↑</span>`;
    const modePill = t.dry_run ? `<span class="pill pill-info">DRY-RUN</span>` : `<span class="pill pill-bid">LIVE</span>`;
    const statusPill = isRunning
      ? `<span class="pill pill-bid">RUNNING</span>`
      : isClosed
        ? `<span class="pill">CLOSED</span>`
        : `<span class="pill pill-ask">PAUSED</span>`;
    const pnlCls = t.pnl_sol > 0 ? "pos" : t.pnl_sol < 0 ? "neg" : "";
    const tokCls = t.token_delta_pct >= 0 ? "pos" : "neg";
    const lastEv = (t.events || [])[0];
    const limTxt = [
      t.take_profit_pct != null ? `TP +${t.take_profit_pct}%` : null,
      t.stop_loss_pct != null ? `SL ${t.stop_loss_pct}%` : null,
      t.trailing_stop_trigger_pct != null ? `TSL ${t.trailing_stop_drop_pct}%@${t.trailing_stop_trigger_pct}%` : null,
    ].filter(Boolean).join(" · ") || "No limits";

    return `
      <article class="task-row" data-tid="${esc(t.task_id)}">
        <div class="task-head">
          <div class="task-title">
            <strong>#${esc(t.task_id)} ${esc(t.symbol)}/SOL</strong>
            ${statusPill} ${sidePill} ${modePill}
            <span class="version-tag">${t.bin_step_bps}bps / ${t.base_fee_pct}% (${t.range_pct}% span)</span>
          </div>
          <div class="task-actions">
            ${!isClosed && t.dry_run ? `<button type="button" class="btn btn-sm act-sim" data-tid="${esc(t.task_id)}">Sim Ping-Pong</button>` : ""}
            ${!isClosed ? `<button type="button" class="btn btn-sm act-topup" data-tid="${esc(t.task_id)}">+ SOL</button>` : ""}
            ${!isClosed ? `<button type="button" class="btn btn-sm act-toggle" data-tid="${esc(t.task_id)}" data-run="${isRunning}">${isRunning ? "Pause" : "Resume"}</button>` : ""}
            ${!isClosed ? `<button type="button" class="btn btn-danger btn-sm act-close" data-tid="${esc(t.task_id)}">Close</button>` : ""}
          </div>
        </div>
        ${renderBinViz(t)}
        <div class="task-grid">
          <div>
            <div class="metric-k">Net PnL</div>
            <div class="metric-val ${pnlCls}">${fmtSol(t.pnl_sol, true)} (${fmtPct(t.pnl_pct, true)})</div>
          </div>
          <div>
            <div class="metric-k">Liquidity (Stacked)</div>
            <div class="metric-val">${Number(t.liquidity_sol_eq).toFixed(4)} SOL <span class="version-tag">/ ${Number(t.initial_sol).toFixed(3)}</span></div>
          </div>
          <div>
            <div class="metric-k">Fees Earned</div>
            <div class="metric-val pos">${Number(t.fees_earned_sol).toFixed(4)} SOL</div>
          </div>
          <div>
            <div class="metric-k">Token Δ · Rebalances</div>
            <div class="metric-val"><span class="${tokCls}">${fmtPct(t.token_delta_pct, true)}</span> · ${t.rebalance_count}x</div>
          </div>
        </div>
        <div class="task-events">
          <span>Limits: ${esc(limTxt)} · Tx Costs: ${Number(t.tx_costs_sol).toFixed(5)} SOL</span>
          <span>${lastEv ? esc(lastEv.msg) : ""}</span>
        </div>
      </article>`;
  }).join("")}</div>`;

  for (const b of box.querySelectorAll(".act-sim")) {
    b.addEventListener("click", async () => {
      try {
        const res = await apiJson(`/api/tasks/${b.dataset.tid}/simulate`, {
          method: "POST",
          body: JSON.stringify({ direction: "pingpong" }),
        });
        toast(`Simulated cycle: ${res.action}`);
        await refreshAll();
      } catch (e) { toast(e.message); }
    });
  }
  for (const b of box.querySelectorAll(".act-topup")) {
    b.addEventListener("click", async () => {
      const val = window.prompt("Add SOL to this task (min 0.01):", "0.25");
      if (!val) return;
      try {
        await apiJson(`/api/tasks/${b.dataset.tid}/topup`, {
          method: "POST",
          body: JSON.stringify({ amount_sol: Number(val) }),
        });
        toast(`Added ${val} SOL`);
        await refreshAll();
      } catch (e) { toast(e.message); }
    });
  }
  for (const b of box.querySelectorAll(".act-toggle")) {
    b.addEventListener("click", async () => {
      const action = b.dataset.run === "true" ? "pause" : "resume";
      try {
        await apiJson(`/api/tasks/${b.dataset.tid}/${action}`, { method: "POST" });
        toast(`Task ${action}d`);
        await refreshAll();
      } catch (e) { toast(e.message); }
    });
  }
  for (const b of box.querySelectorAll(".act-close")) {
    b.addEventListener("click", async () => {
      try {
        await apiJson(`/api/tasks/${b.dataset.tid}/close`, {
          method: "POST",
          body: JSON.stringify({ reason: "Manual close" }),
        });
        toast("Task closed and recorded in Journal");
        await refreshAll();
      } catch (e) { toast(e.message); }
    });
  }
}

function renderJournal() {
  const box = $("#journalContainer");
  const entries = state.journal?.entries || [];
  const s = state.journal?.summary || {};
  $("#journalMeta").textContent = `${s.total_tasks || 0} closed · Net ${fmtSol(s.total_pnl_sol || 0, true)} · Fees ${fmtSol(s.total_fees_sol || 0)} · Win rate ${Number(s.win_rate_pct || 0).toFixed(1)}%`;

  if (!entries.length) {
    box.innerHTML = `
      <div class="state-box">
        <h3>No closed tasks yet</h3>
        <p>Closed Dry-Run and Live tasks are logged here with True Net PnL, stacked fees, and tx costs.</p>
      </div>`;
    return;
  }

  const rows = entries.map(e => `
    <tr>
      <td><strong>${esc(e.symbol)}/SOL</strong><div class="pool-sub">${e.bins} bin · ${e.dry_run ? "Dry-Run" : "Live"}</div></td>
      <td>${Number(e.initial_sol).toFixed(3)} SOL</td>
      <td class="pos">${Number(e.fees_sol).toFixed(4)} SOL</td>
      <td class="${e.pnl_sol >= 0 ? "pos" : "neg"}"><strong>${fmtSol(e.pnl_sol, true)}</strong> (${fmtPct(e.pnl_pct, true)})</td>
      <td>${e.rebalance_count}x</td>
      <td>${esc(e.close_reason)}</td>
    </tr>`).join("");

  box.innerHTML = `
    <div class="table-wrap">
      <table>
        <thead>
          <tr><th>Pool</th><th>Initial</th><th>Fees</th><th>Net PnL</th><th>Rebalances</th><th>Close Reason</th></tr>
        </thead>
        <tbody>${rows}</tbody>
      </table>
    </div>`;
}

function hydrateSettings() {
  const cfg = state.settings;
  if (!cfg) return;
  $("#sMinRatio").value = cfg.screener?.min_fee_binstep_ratio ?? 1.0;
  $("#sMinFee").value = cfg.screener?.min_base_fee_pct ?? 0.8;
  $("#sMinMc").value = cfg.screener?.min_mcap_usd ?? 400000;
  $("#sMinVol1h").value = cfg.screener?.min_vol_1h_usd ?? 8000;
  $("#sMaxCrowd").value = cfg.screener?.max_crowding_ratio ?? 6.0;
  $("#sScanSec").value = cfg.screener?.scan_interval_sec ?? 45;

  $("#fBins").value = cfg.farmer?.default_bins ?? 1;
  $("#fStartSol").value = cfg.farmer?.default_start_sol ?? 0.5;
  $("#fDelay").value = cfg.farmer?.rebalance_delay_sec ?? 8;
  $("#fDownCut").value = cfg.farmer?.max_consecutive_down_flips ?? 6;
  $("#fJupSlip").value = cfg.farmer?.jupiter_slippage_pct ?? 3.0;
  $("#fPrio").value = cfg.farmer?.meteora_priority_fee_sol ?? 0.00001;
  $("#fAutoEnabled").checked = Boolean(cfg.auto_spawn?.enabled);
  $("#fSellOnClose").checked = Boolean(cfg.farmer?.jupiter_sell_on_close ?? true);
}

function openCreateModal(row = null) {
  const fcfg = state.settings?.farmer || {};
  const lim = fcfg.default_limits || {};
  $("#mPool").value = row?.pool || "";
  $("#mSymbol").value = row?.symbol || "";
  $("#mBinStep").value = row?.bin_step_bps || 100;
  $("#mBaseFee").value = row?.base_fee_pct || 2.0;
  $("#mMint").value = row?.token_mint || "";
  $("#mPrice").value = row?.token_price_usd || 1.0;
  $("#mBins").value = fcfg.default_bins ?? 1;
  $("#mSol").value = fcfg.default_start_sol ?? 0.5;
  $("#mDelay").value = fcfg.rebalance_delay_sec ?? 8;
  $("#mTp").value = lim.take_profit_pct ?? 20;
  $("#mSl").value = lim.stop_loss_pct ?? -10;
  $("#mTslTrig").value = lim.trailing_stop_trigger_pct ?? 10;
  $("#mTslDrop").value = lim.trailing_stop_drop_pct ?? 5;
  $("#mDryRun").checked = Boolean(fcfg.default_dry_run ?? true);
  $("#createModal").showModal();
}

async function runScan() {
  state.loadingRadar = true;
  state.radarError = null;
  renderRadar();
  try {
    state.screener = await apiJson("/api/screener/scan", { method: "POST", body: JSON.stringify({}) });
    state.loadingRadar = false;
    await refreshStatus();
    renderRadar();
    toast("Screener updated");
  } catch (e) {
    state.loadingRadar = false;
    state.radarError = e.message;
    renderRadar();
  }
}

async function refreshStatus() {
  state.status = await apiJson("/api/status");
  renderStatus();
}

async function refreshAll() {
  try {
    const [st, sc, tk, jn, cfg] = await Promise.all([
      apiJson("/api/status"),
      apiJson("/api/screener"),
      apiJson("/api/tasks?all=1"),
      apiJson("/api/journal"),
      apiJson("/api/settings"),
    ]);
    state.status = st;
    state.screener = sc;
    state.tasks = tk.tasks || [];
    state.journal = jn;
    state.settings = cfg.settings;
    state.loadingRadar = false;
    state.radarError = null;
    renderStatus();
    renderRadar();
    renderTasks();
    renderJournal();
    hydrateSettings();
  } catch (e) {
    state.loadingRadar = false;
    state.radarError = e.message;
    renderRadar();
  }
}

// Event bindings
for (const btn of $$(".tab-btn")) {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
}
$("#btnScan").addEventListener("click", () => runScan());
$("#btnNewTask").addEventListener("click", () => openCreateModal());
$("#searchPool").addEventListener("input", renderRadar);
$("#onlyPassing").addEventListener("change", renderRadar);
$("#showClosedTasks").addEventListener("change", renderTasks);
$("#closeCreateModal").addEventListener("click", () => $("#createModal").close());
$("#cancelCreateModal").addEventListener("click", () => $("#createModal").close());

$("#createTaskForm").addEventListener("submit", async e => {
  e.preventDefault();
  try {
    const payload = {
      pool: $("#mPool").value.trim(),
      symbol: $("#mSymbol").value.trim(),
      token_mint: $("#mMint").value.trim(),
      bin_step_bps: Number($("#mBinStep").value || 100),
      base_fee_pct: Number($("#mBaseFee").value || 2.0),
      entry_price: Number($("#mPrice").value || 1.0),
      bins: Number($("#mBins").value || 1),
      start_sol: Number($("#mSol").value || 0.5),
      rebalance_delay_sec: Number($("#mDelay").value || 8),
      dry_run: $("#mDryRun").checked,
      limits: {
        take_profit_pct: $("#mTp").value === "" ? null : Number($("#mTp").value),
        stop_loss_pct: $("#mSl").value === "" ? null : Number($("#mSl").value),
        trailing_stop_trigger_pct: $("#mTslTrig").value === "" ? null : Number($("#mTslTrig").value),
        trailing_stop_drop_pct: $("#mTslDrop").value === "" ? null : Number($("#mTslDrop").value),
      },
    };
    await apiJson("/api/tasks/create", { method: "POST", body: JSON.stringify(payload) });
    $("#createModal").close();
    switchTab("farmer");
    toast(`Farmer task started for ${payload.symbol}`);
    await refreshAll();
  } catch (err) {
    toast(err.message);
  }
});

$("#settingsForm").addEventListener("submit", async e => {
  e.preventDefault();
  try {
    const patch = {
      screener: {
        min_fee_binstep_ratio: Number($("#sMinRatio").value),
        min_base_fee_pct: Number($("#sMinFee").value),
        min_mcap_usd: Number($("#sMinMc").value),
        min_vol_1h_usd: Number($("#sMinVol1h").value),
        max_crowding_ratio: Number($("#sMaxCrowd").value),
        scan_interval_sec: Number($("#sScanSec").value),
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
      auto_spawn: {
        enabled: $("#fAutoEnabled").checked,
      },
    };
    await apiJson("/api/settings", { method: "POST", body: JSON.stringify(patch) });
    toast("Settings saved");
    await refreshAll();
  } catch (err) {
    toast(err.message);
  }
});

$("#btnResetSettings").addEventListener("click", async () => {
  try {
    await apiJson("/api/settings/reset", { method: "POST" });
    toast("Settings reset to defaults");
    await refreshAll();
  } catch (err) {
    toast(err.message);
  }
});

refreshAll();
setInterval(() => {
  if (!document.hidden) refreshAll();
}, 10000);

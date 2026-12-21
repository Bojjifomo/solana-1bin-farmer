const state = {
  view: "radar",
  legacyColumns: false,
  mode: "all",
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
};

const $ = sel => document.querySelector(sel);
const $$ = sel => Array.from(document.querySelectorAll(sel));

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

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
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok || data.ok === false) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function switchView(view) {
  state.view = view;
  $("#detailPane").hidden = view !== "radar";
  $(".workspace").classList.toggle("single", view !== "radar");
  window.scrollTo(0, 0);
  for (const b of $$(".topnav .tab")) b.setAttribute("aria-selected", String(b.dataset.view === view));
  for (const b of $$(".bottomnav button")) b.classList.toggle("on", b.dataset.view === view);
  for (const sec of $$(".left > section")) sec.hidden = sec.id !== `view-${view}`;
  if (view === "backtest" && !state.backtest) runBacktest();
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
  $("#stDeployed").textContent = `${deployed.toFixed(3)} SOL`;
  $("#stStacked").textContent = `${stacked.toFixed(3)} SOL`;
  $("#stFees").textContent = `${fees.toFixed(4)} SOL`;
  const pnlEl = $("#stPnl");
  pnlEl.textContent = `${fmtSol(pnl, true)} SOL`;
  pnlEl.className = pnl > 0 ? "pos" : pnl < 0 ? "neg" : "";

  const r = st.regime || { yield: "--", activity: "--", trend: "--" };
  const rc = $("#regimeChip");
  rc.textContent = `● ${r.yield} Yield · ${r.trend}`;
  rc.className = `chip ${r.trend === "Falling" ? "danger" : "live"}`;

  const liveTasks = active.filter(t => !t.dry_run);
  const live = liveTasks.length > 0 || st.live_enabled;
  $("#modeChip").textContent = live ? "LIVE" : "DRY-RUN";
  $("#modeChip").className = live ? "chip danger" : "chip paper";
  $("#walletChip").textContent = st.offline ? "Offline" : st.wallet?.configured ? "Wallet connected" : "Read only";
  $("#practiceBar").classList.toggle("live", live);
  $("#modeMessage").textContent = live
    ? `LIVE · ${liveTasks.length} open live tasks · ${st.live_enabled ? "Real funds at risk" : "Execution unavailable"}`
    : `DRY-RUN · ${st.offline ? "Offline sample pools" : st.source === "fallback-sample" ? "Market feed unavailable · sample pools" : "Paper positions"} · No live trading`;
  const blocked = active.filter(t => t.status === "requires_attention");
  const panel = $("#attention");
  panel.hidden = !blocked.length;
  panel.innerHTML = blocked.map(t => `
    <div class="attn-item">
      <strong>Reconciliation required · ${esc(t.symbol)} · ${esc(t.last_error)}</strong>
      <p>Trading paused. Verify the position and every signature on-chain before releasing this lock.</p>
      <div>Task ${esc(t.task_id)} · Position ${esc(t.position_pubkey || "pending")} · Operation ${esc(t.operation_id)}</div>
      ${(t.reconciliation || []).map(r => `<div class="mono">${esc(r.leg || r.action)} ${esc(r.state)} ${esc(r.sig)} ${esc(r.position)}
        ${r.feeLamports != null ? esc(r.feeLamports) + " lamports" : ""}</div>`).join("")}
      <div class="row attn-actions">
        <button class="btn" type="button" data-reconcile="${esc(t.task_id)}" data-res="pause">Mark Reconciled (Pause)</button>
        <button class="btn danger" type="button" data-reconcile="${esc(t.task_id)}" data-res="close">Mark Reconciled (Close)</button>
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
  $("#nWatch").textContent = String(state.watchlist.size);
  const trigCount = (state.screener?.pools || []).filter(
    r => r.entry_trigger && r.entry_trigger !== "NONE" && !(r.hard_bans || []).length
  ).length;
  const nTrig = $("#nTrig");
  if (nTrig) nTrig.textContent = String(trigCount);
}

function filteredPools() {
  const q = ($("#qSearch").value || "").trim().toLowerCase();
  const minRatio = Number($("#minRatioFilter").value || 0);
  const hideSkip = $("#hideSkip").checked;
  return (state.screener?.pools || []).filter(r => {
    if (state.mode === "triggers" && (!r.entry_trigger || r.entry_trigger === "NONE" || (r.hard_bans || []).length)) return false;
    if (state.mode === "pass" && !r.passes_gates) return false;
    if (state.mode === "aplus" && r.tier !== "A+") return false;
    if (state.mode === "watch" && !state.watchlist.has(r.pool)) return false;
    if (hideSkip && r.tier === "SKIP") return false;
    if (state.mode !== "triggers" && Number(r.fee_binstep_ratio || 0) < minRatio) return false;
    if (q && !r.symbol.toLowerCase().includes(q) && !r.pool.toLowerCase().includes(q)) return false;
    return true;
  });
}

const metric = (value, suffix = "", decimals = 2) =>
  Number.isFinite(value) ? value.toFixed(decimals) + suffix : "—";

function gateReasons(r) {
  const reasons = [...(r.gate_notes || []), ...(r.hard_bans || []).map(b => b.label)];
  if (r.sample || state.screener?.source !== "live-meteora") reasons.unshift("Sample data");
  if (!r.sample && (!r.oldest_observation ||
      Date.now()/1000 - r.oldest_observation > (state.settings?.microstructure?.max_age_sec ?? 120))) {
    reasons.push("Fresh scan required");
  }
  return [...new Set(reasons)];
}

const columns = [
  ["Eff. fee", "Base + var."], ["Wall", "Air pocket"], ["Bin-0 skew", "SOL share"],
  ["Toxicity", "Flow · route"], ["Freshness", "Confidence"], ["Net EV/h", "After costs"], ["Crowding", "Exit status"],
];

function observations(r) {
  const age = r.oldest_observation ? Math.max(0, Date.now()/1000 - r.oldest_observation) : null;
  const stale = age > (state.settings?.microstructure?.max_age_sec ?? 120);
  const task = state.tasks.find(t => t.pool === r.pool && t.status !== "CLOSED");
  const flag = (v, yes, no) => v == null ? "Unknown" : v ? yes : no;
  const cells = [
    [metric(r.effective_fee_pct, "%", 3), `${metric(r.base_fee_pct, "", 1)} + ${metric(r.variable_fee_pct, "", 3)}`],
    [metric(r.support_wall_ratio, "×"), flag(r.air_pocket_risk, "Pocket risk", "Buffered"), r.air_pocket_risk],
    [metric(r.bin0_sol_share_pct, "%", 1), flag(r.depletion_risk, "Depleted", "Available"), r.depletion_risk],
    [metric(r.toxicity_score, "/100", 0), r.route_share == null ? "Unknown" : `${metric(r.flow_symmetry*100, "%", 0)} · ${metric(r.route_share*100, "%", 0)}`, r.toxicity_score >= 75],
    [r.sample ? "Sample" : metric(age, "s", 0), r.sample ? "Offline" : stale ? "Stale" : r.confidence, stale],
    [metric(r.modeled_net_ev_hr_pct, "%", 3), "Modeled", r.modeled_net_ev_hr_pct < 0],
    [task ? metric(task.current_bin_share_pct, "%", 1) : "—", r.crowding_exit || task?.crowding_exit ? "EXIT" : task ? "Tracking" : "No task", task?.crowding_exit],
  ];
  return cells.map(([val, note, danger], i) => `<td class="r observation ${danger ? "neg" : ""}" data-label="${columns[i][0]}">
    <strong>${esc(val)}</strong><div class="pool-sub">${esc(note)}</div></td>`).join("");
}

function renderRadar() {
  const root = $("#radarRoot");
  if (state.loading) {
    root.innerHTML = `<div class="skel"></div><div class="skel"></div><div class="skel"></div>`;
    return;
  }
  if (state.error) {
    root.innerHTML = `<div class="state-box"><h3>Scan error</h3><p>${esc(state.error)}</p><button type="button" class="btn btn-primary" id="retryScan">Retry</button></div>`;
    $("#retryScan")?.addEventListener("click", runScan);
    return;
  }

  const rows = filteredPools();
  const w = state.win;
  const ts = state.screener?.scanned_at ? new Date(state.screener.scanned_at * 1000).toLocaleTimeString() : "--";
  $("#scanMeta").textContent = `${rows.length} pools · ${state.screener?.source || "idle"} · ${ts}`;

  if (!rows.length) {
    const emptyMsg = state.mode === "triggers"
      ? "Belum ada Trigger A/B/C yang lolos syarat (Ratio >= 1.8x, Monopoly, IL <= 15m, bukan Larangan Keras). Tahan dulu, jangan maksa entry."
      : "Lower Min Ratio or switch to ALL mode.";
    root.innerHTML = `<div class="state-box"><h3>${state.mode === "triggers" ? "No active Trigger A/B/C" : "No pools match filter"}</h3><p>${esc(emptyMsg)}</p><button type="button" class="btn btn-primary" id="resetFilterBtn">Show All</button></div>`;
    $("#resetFilterBtn")?.addEventListener("click", () => {
      state.mode = "all";
      $("#minRatioFilter").value = "0";
      $("#hideSkip").checked = false;
      $("#qSearch").value = "";
      for (const b of $$("#modeSeg button")) b.classList.toggle("on", b.dataset.m === "all");
      renderRadar();
    });
    return;
  }

  const volKey = `vol_${w}_usd`;
  const feeKey = `fees_${w}_usd`;
  const vtKey = `vol_tvl_${w}_pct`;

  const body = rows.map(r => {
    const sel = state.selectedPool === r.pool ? "selected" : "";
    const watched = state.watchlist.has(r.pool);
    const tierCls = r.tier === "A+" ? "badge-bid" : r.tier === "A" ? "badge-info" : r.tier === "B" ? "badge-ask" : "";
    const ratioCls = r.fee_binstep_ratio >= 2.0 ? "pos" : r.fee_binstep_ratio < 1.5 ? "neg" : "";
    const issues = gateReasons(r);
    const bans = r.hard_bans || [];
    const trigBadge = r.entry_trigger && r.entry_trigger !== "NONE"
      ? `<span class="badge badge-bid">${esc(r.entry_trigger.replace("_", " "))}</span>`
      : "";
    const gateBadge = issues.length ? `<span class="badge ${r.sample ? "badge-ask" : "badge-danger"}" title="${esc(issues.join(" · "))}">${r.sample ? "PAPER" : "REFUSE"}</span>` : "";
    return `
      <tr class="${sel}" data-pool="${esc(r.pool)}">
        <td>
          <div class="pool-name">
            <button type="button" class="btn-ghost watch-btn ${watched ? "watched" : ""}" data-pool="${esc(r.pool)}" aria-label="Toggle watchlist">${watched ? "★" : "☆"}</button>
            <button type="button" class="pool-select">${esc(r.symbol)}/SOL</button>
            <span class="badge ${tierCls}">${esc(r.tier)} ${r.score}</span>
            ${trigBadge} ${gateBadge}
          </div>
          <div class="pool-sub">${r.bin_step_bps} bps · ${r.fee_binstep_ratio}× · ${fmtUsd(r[volKey])} /${w}</div>
        </td>
        ${state.legacyColumns ? `
        <td class="r ${ratioCls}">
          <strong>${Number(r.fee_binstep_ratio).toFixed(2)}x</strong>
          <div class="pool-sub">edge ${fmtPct(r.ev_edge_pct_per_cross, true)}</div>
        </td>
        <td class="r">
          <strong>${fmtUsd(r.near_bin3_tvl_usd ?? r.est_active_bin_tvl_usd)}</strong>
          <div class="pool-sub">share ${Number(r.your_share_pct || 0).toFixed(1)}% · TVL ${fmtUsd(r.tvl_usd)}</div>
        </td>
        <td class="r">
          <strong>${fmtUsd(r[volKey])}</strong>
          <div class="pool-sub">${Number(r[vtKey] || 0).toFixed(1)}% V/T</div>
        </td>
        <td class="r">
          <strong class="${r.il_breakeven_grade === "FAST" ? "pos" : r.il_breakeven_grade === "MOD" ? "warn" : "neg"}">${Number(r.il_breakeven_min || 999).toFixed(1)}m ${esc(r.il_breakeven_grade || "")}</strong>
          <div class="pool-sub">${Number(r.est_yield_1h_pct).toFixed(1)}%/h · ${fmtUsd(r[feeKey])}</div>
        </td>
        <td class="r">
          <button type="button" class="btn ${bans.length ? "btn-danger" : "btn-primary"} quick-farm-btn" data-pool="${esc(r.pool)}">1-Bin</button>
        </td>
      ` : observations(r)}
      </tr>`;
  }).join("");

  root.innerHTML = `
    <table>
      <thead>
        <tr>
          <th>Pool<small>Step · ratio · volume</small></th>
          ${state.legacyColumns ? `
          <th class="r">RATIO<small>fee/step · EV</small></th>
          <th class="r">NEAR ±3 TVL<small>your share · pool TVL</small></th>
          <th class="r">VOL ${w.toUpperCase()}<small>vol / TVL %</small></th>
          <th class="r">IL COVER<small>yield 1h · fees ${w}</small></th>
          <th class="r">OPEN<small>drawer</small></th>` :
            columns.map(([name, note]) => `<th class="r">${name}<small>${note}</small></th>`).join("")}
        </tr>
      </thead>
      <tbody>${body}</tbody>
    </table>`;

  for (const tr of root.querySelectorAll("tbody tr")) {
    tr.addEventListener("click", e => {
      if (e.target.closest(".watch-btn")) return;
      state.selectedPool = tr.dataset.pool;
      renderRadar();
      renderDetail();
      if (matchMedia("(max-width:1020px)").matches) $("#detailPane").scrollIntoView();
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
}

function renderDepthSvg(bins) {
  if (!bins || !bins.length) return "";
  const maxSol = Math.max(...bins.map(b => Number(b.totalSolEq || 0)), 0.1);
  const w = 100 / bins.length;
  const rects = bins.map((b, i) => {
    const val = Number(b.totalSolEq || 0);
    const h = Math.max(4, (val / maxSol) * 58);
    const x = (i * w + 1).toFixed(1);
    const rw = Math.max(2, w - 2).toFixed(1);
    const y = (64 - h).toFixed(1);
    const off = Number(b.offset ?? (i - Math.floor(bins.length / 2)));
    const fill = b.isActive ? "var(--text)" : off < 0 ? "var(--green)" : "var(--yellow)";
    const label = `Bin ${off >= 0 ? "+" : ""}${off}: ${val.toFixed(2)} SOL${b.isActive ? " (Active)" : ""}`;
    return `<rect x="${x}" y="${y}" width="${rw}" height="${h.toFixed(1)}" rx="1.2" fill="${fill}"><title>${esc(label)}</title></rect>`;
  }).join("");
  return `<svg class="depth-svg" viewBox="0 0 100 66" preserveAspectRatio="none" aria-label="Near-bin liquidity depth">${rects}</svg>`;
}

function renderDetail() {
  const pane = $("#detailPane");
  const poolObj = (state.screener?.pools || []).find(p => p.pool === state.selectedPool) || (state.screener?.pools || [])[0];
  if (!poolObj) {
    pane.innerHTML = `<div class="state-box"><h3>No pool selected</h3><p>Run a scan to inspect Active-Bin metrics.</p></div>`;
    return;
  }
  state.selectedPool = poolObj.pool;
  const fcfg = state.settings?.farmer || {};
  const lim = fcfg.default_limits || {};
  const bins = fcfg.default_bins ?? 1;
  const startSol = fcfg.default_start_sol ?? 0.5;
  const rangePct = (((1 + poolObj.bin_step_bps / 10000) ** bins - 1) * 100).toFixed(2);
  const ilCls = poolObj.il_breakeven_grade === "FAST" ? "pos" : poolObj.il_breakeven_grade === "MOD" ? "warn" : "neg";

  const issues = gateReasons(poolObj);
  const canLive = state.status?.live_enabled && poolObj.passes_gates && !issues.length;
  const bans = poolObj.hard_bans || [];
  let signalHtml = "";
  if (bans.length) {
    signalHtml = `<div class="signal-banner ban"><strong>⛔ LARANGAN KERAS (${bans.map(b => esc(b.label)).join(" · ")})</strong>${bans.map(b => `<div>• ${esc(b.reason)}</div>`).join("")}</div>`;
  } else if (poolObj.entry_trigger && poolObj.entry_trigger !== "NONE") {
    signalHtml = `<div class="signal-banner trig"><strong>${esc(poolObj.trigger_label || poolObj.entry_trigger)}</strong><div>${esc(poolObj.trigger_reason)}</div></div>`;
  }

  pane.innerHTML = `
    <div class="detail-head">
      <div>
        <h2>${esc(poolObj.symbol)}/SOL</h2>
        <div class="pool-sub">${poolObj.bin_step_bps} bps · ${poolObj.base_fee_pct}% fee · ${fmtUsd(poolObj.mcap_usd)} cap</div>
      </div>
      <span class="badge ${poolObj.tier === "A+" ? "badge-bid" : "badge-info"}">${esc(poolObj.tier)} · ${poolObj.score}</span>
    </div>

    ${issues.length ? `<div class="refusal"><b>Live entry blocked</b><div>${esc(issues.join(" · "))}</div></div>` : ""}
    ${signalHtml}

    <div class="depth-box">
      <div class="depth-head">
        <span class="kv-k">Bin Depth (±5 bins · ${poolObj.onchain_verified ? "On-Chain" : "Est."})</span>
        <span class="muted mono">±3: ${fmtUsd(poolObj.near_bin3_tvl_usd)}</span>
      </div>
      ${renderDepthSvg(poolObj.sol_is_x && poolObj.onchain_verified ? poolObj.bins_depth.map(b => ({...b, offset:-b.offset})).reverse() : poolObj.bins_depth || [])}
      <div class="depth-axis"><span>-5 (SOL ↓)</span><span>ACTIVE</span><span>+5 (TOK ↑)</span></div>
    </div>

    <div class="detail-grid">
      <div><div class="kv-k">Fee / BinStep</div><div class="kv-v ${poolObj.fee_binstep_ratio >= 2.0 ? "pos" : ""}">${Number(poolObj.fee_binstep_ratio).toFixed(2)}x</div></div>
      <div><div class="kv-k">IL Breakeven</div><div class="kv-v ${ilCls}">${Number(poolObj.il_breakeven_min || 999).toFixed(1)}m (${esc(poolObj.il_breakeven_grade || "--")})</div></div>
      <div><div class="kv-k">Est. Yield / 1h</div><div class="kv-v pos">${Number(poolObj.est_yield_1h_pct).toFixed(1)}% <span class="muted">(${Number(poolObj.your_share_pct || 0).toFixed(1)}% sh)</span></div></div>
      <div><div class="kv-k">Fee Monopoly</div><div class="kv-v ${poolObj.has_cheaper_pool ? "neg" : "pos"}">${poolObj.has_cheaper_pool ? `NO (${poolObj.cheapest_sibling_fee_pct}%)` : "YES"}</div></div>
      <div><div class="kv-k">TA Signal</div><div class="kv-v ${poolObj.ta_pass ? "pos" : poolObj.ta_signal === "FREEFALL" ? "neg" : ""}">${esc((poolObj.ta_signal || "NEUTRAL").replace(/_/g, " "))}</div></div>
      <div><div class="kv-k">Transfer tax</div><div class="kv-v ${poolObj.tax_pct == null ? "warn" : ""}">${poolObj.sample || poolObj.tax_pct == null ? "Unknown" : fmtPct(poolObj.tax_pct)}</div></div>
      <div><div class="kv-k">Min. viable SOL</div><div class="kv-v">${metric(poolObj.min_viable_sol, "", 4)}</div></div>
      <div><div class="kv-k">Avg. swap · 5m</div><div class="kv-v">${poolObj.avg_swap_usd == null ? "—" : fmtUsd(poolObj.avg_swap_usd)}</div></div>
      <div><div class="kv-k">Modeled net EV/h</div><div class="kv-v">${metric(poolObj.modeled_net_ev_hr_pct, "%", 3)}</div></div>
      <div><div class="kv-k">Target share</div><div class="kv-v">${metric(poolObj.bin_share_pct, "%")}</div></div>
      <div class="model-note muted">Scenario at ${metric(poolObj.size_sol, " SOL")} after costs. Flow shows symmetry and route share. Missing measurements display as —.</div>
    </div>

    <form class="plan-form" id="launchForm">
      <h3>Launch 1-Bin Zero-Swap Plan</h3>
      <div class="field-row">
        <div class="field">
          <label for="dBins">Bins (1-15)</label>
          <input class="input" id="dBins" type="number" min="1" max="15" value="${bins}" required />
        </div>
        <div class="field">
          <label for="dSol">Start SOL</label>
          <input class="input" id="dSol" type="number" step="0.01" min="0.01" value="${startSol}" required />
        </div>
      </div>
      <div class="field-row">
        <div class="field">
          <label for="dTp">Take Profit (%)</label>
          <input class="input" id="dTp" type="number" step="1" value="${lim.take_profit_pct ?? 20}" />
        </div>
        <div class="field">
          <label for="dSl">Stop Loss (%)</label>
          <input class="input" id="dSl" type="number" step="1" value="${lim.stop_loss_pct ?? -10}" />
        </div>
      </div>
      <div class="field-row">
        <div class="field">
          <label for="dTslTrig">TSL Trigger (%)</label>
          <input class="input" id="dTslTrig" type="number" step="1" value="${lim.trailing_stop_trigger_pct ?? 10}" />
        </div>
        <div class="field">
          <label for="dTslDrop">TSL Drop (%)</label>
          <input class="input" id="dTslDrop" type="number" step="1" value="${lim.trailing_stop_drop_pct ?? 5}" />
        </div>
      </div>
      <div class="field">
        <label for="dDelay">Anti-Whipsaw Delay (sec)</label>
        <input class="input" id="dDelay" type="number" min="0" max="120" value="${fcfg.rebalance_delay_sec ?? 8}" />
      </div>
      <div class="plan-preview" id="planPreview">
        SOL under price: -${rangePct}% · Rent ~0.042 SOL (returned on Close)
      </div>
      <label class="check-lbl mb-2">
        <input type="checkbox" id="dDryRun" checked ${canLive ? "" : "disabled"} />
        Dry-Run / Paper Mode
      </label>
      <button id="launch" type="submit" class="btn btn-primary btn-block">Start paper task</button>
    </form>`;

  $("#dDryRun").onchange = () => {
    const paper = $("#dDryRun").checked;
    $("#launch").className = "btn btn-block " + (paper ? "btn-primary" : "btn-danger");
    $("#launch").textContent = paper ? "Start paper task" : "Start LIVE task";
  };
  $("#dBins")?.addEventListener("input", () => {
    const b = Math.max(1, Math.min(15, Number($("#dBins").value || 1)));
    const rp = (((1 + poolObj.bin_step_bps / 10000) ** b - 1) * 100).toFixed(2);
    $("#planPreview").textContent = `SOL under price: -${rp}% · Rent ~0.042 SOL (returned on Close)`;
  });

  $("#launchForm")?.addEventListener("submit", async e => {
    e.preventDefault();
    try {
      await apiJson("/api/tasks/create", {
        method: "POST",
        body: JSON.stringify({
          pool: poolObj.pool,
          symbol: poolObj.symbol,
          token_mint: poolObj.token_mint,
          bin_step_bps: poolObj.bin_step_bps,
          base_fee_pct: poolObj.base_fee_pct,
          entry_price: poolObj.token_price_usd || 1.0,
          bins: Number($("#dBins").value || 1),
          start_sol: Number($("#dSol").value || 0.5),
          rebalance_delay_sec: Number($("#dDelay").value || 8),
          dry_run: $("#dDryRun").checked,
          limits: {
            take_profit_pct: $("#dTp").value === "" ? null : Number($("#dTp").value),
            stop_loss_pct: $("#dSl").value === "" ? null : Number($("#dSl").value),
            trailing_stop_trigger_pct: $("#dTslTrig").value === "" ? null : Number($("#dTslTrig").value),
            trailing_stop_drop_pct: $("#dTslDrop").value === "" ? null : Number($("#dTslDrop").value),
          },
        }),
      });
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
    root.innerHTML = `<div class="state-box"><h3>No active 1-bin tasks</h3><p>Pick a pool in Radar and click Start 1-Bin Farmer in the right drawer.</p><button type="button" class="btn btn-primary" id="goRadarBtn">Open Radar</button></div>`;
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
            <span class="badge ${running ? "badge-bid" : closed ? "" : "badge-ask"}">${esc(t.status)}</span>
            ${sideBadge}
            <span class="badge ${t.dry_run ? "badge-info" : "badge-bid"}">${t.dry_run ? "PAPER" : "LIVE"}</span>
            <span class="muted mono">${t.bin_step_bps}bps/${t.base_fee_pct}% (${t.range_pct}%)</span>
          </div>
          <div class="task-actions">
            ${running && t.dry_run ? `<button type="button" class="btn act-sim" data-id="${esc(t.task_id)}">Sim Ping-Pong</button>` : ""}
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
            <th>STRATEGY / EXIT RULE</th>
            <th class="r">WIN</th>
            <th class="r">AVG PNL</th>
            <th class="r">LORO EX-BEST</th>
            <th class="r">MAX DD</th>
            <th class="r">SWAP/TAX SOL</th>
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
  $("#journalSummary").textContent = `${s.total_tasks || 0} closed · Win ${Number(s.win_rate_pct || 0).toFixed(1)}% · Net ${fmtSol(s.total_pnl_sol || 0, true)} SOL · Fees ${Number(s.total_fees_sol || 0).toFixed(4)} SOL`;

  if (!entries.length) {
    root.innerHTML = `<div class="state-box"><h3>No closed tasks yet</h3><p>Close a Dry-Run or Live task to log True Net PnL here.</p></div>`;
    return;
  }

  root.innerHTML = `
    <table>
      <thead>
        <tr><th>POOL</th><th class="r">INITIAL</th><th class="r">FEES</th><th class="r">NET PNL</th><th class="r">FLIPS</th><th>EXIT REASON</th></tr>
      </thead>
      <tbody>
        ${entries.map(e => `
          <tr>
            <td><strong>${esc(e.symbol)}/SOL</strong> <span class="badge">${e.bins}b · ${e.dry_run ? "PAPER" : "LIVE"}</span></td>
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
  if (!c) return;
  $("#sMinRatio").value = c.screener?.min_fee_binstep_ratio ?? 1.0;
  $("#sMinFee").value = c.screener?.min_base_fee_pct ?? 0.8;
  $("#sMinMc").value = c.screener?.min_mcap_usd ?? 400000;
  $("#sMinVol1h").value = c.screener?.min_vol_1h_usd ?? 8000;
  $("#fBins").value = c.farmer?.default_bins ?? 1;
  $("#fStartSol").value = c.farmer?.default_start_sol ?? 0.5;
  $("#fDelay").value = c.farmer?.rebalance_delay_sec ?? 8;
  $("#fDownCut").value = c.farmer?.max_consecutive_down_flips ?? 6;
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
    state.screener = await apiJson("/api/screener/scan", { method: "POST", body: JSON.stringify({inspect_onchain: true}) });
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
    const [st, sc, tk, jn, cfg, wl, fd] = await Promise.all([
      apiJson("/api/status"),
      apiJson("/api/screener"),
      apiJson("/api/tasks?all=1"),
      apiJson("/api/journal"),
      apiJson("/api/settings"),
      apiJson("/api/watchlist"),
      apiJson("/api/feed"),
    ]);
    state.status = st;
    state.screener = sc;
    state.tasks = tk.tasks || [];
    state.journal = jn;
    state.settings = cfg.settings;
    state.watchlist = new Set(wl.watchlist || []);
    state.feed = fd.feed || [];
    state.loading = false;
    state.error = null;
    renderTopBar();
    renderRadar();
    if (!$("#launchForm")?.contains(document.activeElement) && !$("#launchForm")?.dataset.edited) renderDetail();
    renderFarmer();
    renderJournal();
    renderFeed();
    if (!$("#settingsModal").open) hydrateSettings();
  } catch (e) {
    state.loading = false;
    state.error = e.message;
    renderRadar();
  }
}

// Event listeners
$("#detailPane").addEventListener("input", () => { $("#launchForm").dataset.edited = "true"; });
$("#columnToggle").onclick = e => {
  state.legacyColumns = !state.legacyColumns;
  e.currentTarget.setAttribute("aria-pressed", String(state.legacyColumns));
  e.currentTarget.textContent = state.legacyColumns ? "Microstructure" : "Volume & yield";
  $("#radarRoot").classList.toggle("legacy", state.legacyColumns);
  renderRadar();
};
$("#stressTest").onclick = async () => {
  try {
    const report = await apiJson("/api/backtest", {method:"POST", body:JSON.stringify({mode:"stress"})});
    const m = report.walk_forward;
    $("#stressOutput").textContent = `Synthetic walk-forward · ${m.count} cycles · ${Object.keys(report.loto).length} mint folds · EV ${fmtSol(m.net_ev_cycle_sol)} SOL/cycle · 95% interval ${m.cycle_ci95?.map(v=>fmtSol(v)).join(" to ")} · p99 drawdown ${fmtPct(m.p99_drawdown_pct)}`;
  } catch (err) { toast(err.message); }
};
for (const b of $$(".topnav .tab, .bottomnav button")) {
  b.addEventListener("click", () => switchView(b.dataset.view));
}
for (const b of $$("#modeSeg button")) {
  b.addEventListener("click", () => {
    state.mode = b.dataset.m;
    for (const x of $$("#modeSeg button")) x.classList.toggle("on", x === b);
    renderRadar();
  });
}
for (const b of $$("#winSeg button")) {
  b.addEventListener("click", () => {
    state.win = b.dataset.w;
    for (const x of $$("#winSeg button")) x.classList.toggle("on", x === b);
    renderRadar();
  });
}

$("#qSearch").addEventListener("input", renderRadar);
$("#minRatioFilter").addEventListener("change", renderRadar);
$("#hideSkip").addEventListener("change", renderRadar);
$("#showClosed").addEventListener("change", renderFarmer);
$("#btnQuickScan").addEventListener("click", runScan);
$("#btnFeed").addEventListener("click", () => $("#actPanel").classList.toggle("hidden"));
$("#closeFeedBtn").addEventListener("click", () => $("#actPanel").classList.add("hidden"));
$("#btnSettings").addEventListener("click", () => $("#settingsModal").showModal());
$("#closeSettingsBtn").addEventListener("click", () => $("#settingsModal").close());

$("#btForm").addEventListener("submit", e => { e.preventDefault(); runBacktest(); });

$("#settingsForm").addEventListener("submit", async e => {
  e.preventDefault();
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
      recorder: {enabled: $("#recordTape").checked},
      microstructure: {crowding_exit_enabled: $("#crowdEnabled").checked, crowding_drop_pct: Number($("#crowdDrop").value)},
      auto_spawn: { enabled: $("#fAutoEnabled").checked },
    }),
  });
  $("#settingsModal").close();
  toast("Settings saved");
  await refreshAll();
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
  if (e.key === "Escape") $("#actPanel").classList.add("hidden");
});

refreshAll();
setInterval(() => { if (!document.hidden) refreshAll(); }, 10000);

import { esc, renderDepth } from "./depth.js?v=3";
import { initArena, renderArena } from "./arena.js?v=3";
import { initLab, renderLab, startLab } from "./lab.js?v=4";
import { copyStudy, initStudy, renderStudy, toggleStudy } from "./study.js?v=4";
import { initBacklog, loadBacklog, renderBacklog, reportClient } from "./backlog.js?v=3";
import { renderHome } from "./home.js?v=3";
import { say } from "./words.js?v=2";
import { renderChart } from "./chart.js?v=1";
import { heads, nextSort, sorted } from "./split.js?v=1";

const state = {
  view: "home",
  microColumns: false,
  mode: "asym",
  win: "1h",
  selectedPool: null,
  status: null,
  screener: null,
  tasks: [],
  journal: null,
  settings: null,
  sort: null,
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
  candles: {},
  opened: new Set(),
  study: null,
  backlog: null,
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

// One menu entry can hold several views. The first one opens by default.
const GROUPS = {
  home: [["home", "Beranda"]],
  radar: [["radar", "Cari koin"]],
  farmer: [["farmer", "Terbuka"], ["journal", "Riwayat"]],
  study: [["study", "Model Study"], ["lab", "Coin Lab"], ["arena", "Paper Arena"], ["backtest", "Backtest"]],
};
const SPLIT = ["radar", "lab", "study"];  // List on the left, detail on the right.
const VIEWS = [...Object.values(GROUPS).flat().map(v => v[0]), "backlog"];

/** `pool` is the open item: a pool address, or a coin or method in Riset. */
function switchView(view, { pool = null, push = true } = {}) {
  const from = state.view;
  if (view !== from) state.previousView = from;
  state.view = view;
  if (pool && view === "radar") state.selectedPool = pool;
  document.body.classList.toggle("detail-open", SPLIT.includes(view) && Boolean(pool));
  if (push) history.pushState(null, "", `#${view}${pool ? `/${pool}` : ""}`);
  $("#detailPane").hidden = !SPLIT.includes(view);
  $(".workspace").classList.toggle("single", !SPLIT.includes(view));
  if (view !== from) window.scrollTo(0, 0);
  const group = Object.keys(GROUPS).find(g => GROUPS[g].some(v => v[0] === view));
  for (const b of $$("[data-group]")) {
    if (b.dataset.group === group) b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  }
  $("#btnBacklog").classList.toggle("on", view === "backlog");
  const siblings = GROUPS[group] || [];
  $("#subnav").hidden = siblings.length < 2;
  $("#subnav").innerHTML = siblings.map(([id, label]) => `<button type="button" data-view="${id}"${id === view ? ' aria-current="page"' : ""}>${label}</button>`).join("");
  for (const sec of $$(".left > section")) sec.hidden = sec.id !== `view-${view}`;
  if (view === "home") showHome();
  if (view === "radar") { renderRadar(); if (!state.loading) renderDetail(); }
  if (view === "backtest" && !state.backtest) runBacktest();
  if (view === "arena") renderArena();
  if (view === "lab") renderLab(null, null, pool ?? undefined);
  if (view === "study") renderStudy(null, pool ?? undefined);
  if (view === "backlog") renderBacklog();
}

/** The address bar keeps the view, so refresh and the phone's back gesture both work. */
function route() {
  const [view, pool] = location.hash.slice(1).split("/");
  switchView(VIEWS.includes(view) ? view : "home", { pool: SPLIT.includes(view) && pool ? decodeURIComponent(pool) : null, push: false });
}

function showHome() {
  renderHome({ status: state.status, study: state.study, backlog: state.backlog, tasks: state.tasks, journal: state.journal, pools: state.screener?.pools || [] }, async (action, pool) => {
    if (action === "toggle-study") return toggleStudy();
    if (action === "copy-study") { switchView("study"); return copyStudy(); }
    if (action === "pool") return switchView("radar", { pool });
    if (action === "start") return quickStartPool(state.screener.pools.find(p => p.pool === pool), 0.5);
    return switchView(action);
  });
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
  const active = state.tasks.filter(t => t.status !== "CLOSED");
  const deployed = active.reduce((a, t) => a + Number(t.initial_sol || 0), 0);
  const stacked = active.reduce((a, t) => a + Number(t.liquidity_sol_eq || 0), 0);
  const fees = active.reduce((a, t) => a + Number(t.fees_earned_sol || 0), 0);
  const pnl = active.reduce((a, t) => a + Number(t.pnl_sol || 0), 0);

  for (const el of $$('[data-count="tasks"]')) { el.textContent = String(active.length); el.hidden = !active.length; }
  $("#stDeployed").textContent = deployed.toFixed(2);
  $("#stStacked").textContent = stacked.toFixed(2);
  $("#stFees").textContent = fees.toFixed(3);
  const pnlEl = $("#stPnl");
  pnlEl.textContent = `${pnl >= 0 ? "+" : ""}${pnl.toFixed(3)}`;
  pnlEl.className = pnl > 0 ? "pos" : pnl < 0 ? "neg" : "";

  const r = st.regime || { yield: "--", activity: "--", trend: "--" };
  const rc = $("#regimeChip");
  const word = { Low: "rendah", Medium: "sedang", High: "tinggi", Falling: "turun", Rising: "naik", Choppy: "naik-turun" };
  rc.textContent = `Fee pasar ${word[r.yield] || r.yield}, harga ${word[r.trend] || r.trend}`;

  const liveTasks = active.filter(t => !t.dry_run);
  const live = liveTasks.length > 0 || st.live_enabled;
  $("#modeChip").textContent = live ? "LIVE" : "PAPER";
  $("#modeChip").className = live ? "chip danger" : "chip paper";
  $("#walletChip").textContent = st.offline ? "Offline" : st.wallet?.configured ? "Wallet terhubung" : "Tanpa wallet";
  $("#practiceBar").classList.toggle("live", live);
  $("#modeMessage").textContent = live
    ? `LIVE, uang asli. ${liveTasks.length} posisi live terbuka. ${st.live_enabled ? "" : "Eksekusi lagi nggak tersedia."}`
    : st.offline ? "Offline. Semua koin di sini cuma contoh." : st.source === "fallback-sample" ? "Data pasar nggak kebaca, jadi yang tampil koin contoh." : "";
  if (state.settingsError) $("#modeMessage").textContent = `File pengaturan bermasalah: ${state.settingsError}. Dipakai pengaturan aman dan posisi live diblokir. Reset pengaturan buat lanjut.`;
  $("#practiceBar").hidden = !$("#modeMessage").textContent;

  // Reconciliation lockout panel
  const blocked = active.filter(t => t.status === "requires_attention");
  const panel = $("#attention");
  panel.hidden = !blocked.length;
  panel.innerHTML = blocked.map(t => `
    <div class="attn-item">
      <strong>Perlu dicek · ${esc(t.symbol)} · ${esc(t.last_error)}</strong>
      <p>Trading dihentikan dulu. Cek posisi dan semua signature di chain sebelum kunci ini dibuka.</p>
      <div class="mono">Task ${esc(t.task_id)} · Position ${esc(t.position_pubkey || "pending")} · Operation ${esc(t.operation_id)}</div>
      ${(t.reconciliation || []).map(rec => `<div class="mono">${esc(rec.leg || rec.action)} ${esc(rec.state)} ${esc(rec.sig)} ${esc(rec.position)} ${rec.feeLamports != null ? esc(rec.feeLamports) + " lamports" : ""}</div>`).join("")}
      <div class="attn-actions">
        <button class="btn" type="button" data-reconcile="${esc(t.task_id)}" data-res="pause">Sudah dicek, pause</button>
        <button class="btn btn-danger" type="button" data-reconcile="${esc(t.task_id)}" data-res="close">Sudah dicek, tutup</button>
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
        toast(`Posisi ${tid} ditandai sudah dicek`);
        await refreshAll();
      } catch (e) {
        toast(`Gagal: ${e.message}`);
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
  ["Fee efektif", "dasar + variabel"], ["Tembok beli", "di bawah bid"], ["Porsi SOL", "di bin aktif"],
  ["Toxicity", "arah · rute"], ["Umur data", "keyakinan"], ["EV bersih/jam", "setelah biaya"], ["Porsi lu", "di bin"],
];

function microCells(r) {
  const age = r.oldest_observation ? Math.max(0, Date.now() / 1000 - r.oldest_observation) : null;
  const stale = age != null && age > (state.settings?.microstructure?.max_age_sec ?? 120);
  const task = state.tasks.find(t => t.pool === r.pool && t.status !== "CLOSED");
  const flag = (v, yes, no) => (v == null ? "Belum tahu" : v ? yes : no);
  const cells = [
    [metric(r.effective_fee_pct, "%", 3), `${metric(r.base_fee_pct, "", 1)} + ${metric(r.variable_fee_pct, "", 3)}`],
    [metric(r.support_wall_ratio, "×"), flag(r.air_pocket_risk, "Kosong", "Ada tembok"), r.air_pocket_risk],
    [metric(r.bin0_sol_share_pct, "%", 1), flag(r.depletion_risk, "Habis", "Ada"), r.depletion_risk],
    [metric(r.toxicity_score, "/100", 0), r.route_share == null ? "Belum tahu" : `${metric(r.flow_symmetry * 100, "%", 0)} · ${metric(r.route_share * 100, "%", 0)}`, r.toxicity_score >= 75],
    [r.sample ? "Contoh" : metric(age, "s", 0), r.sample ? "Offline" : stale ? "Basi" : r.confidence, stale],
    [metric(r.modeled_net_ev_hr_pct, "%", 3), "hitungan model", r.modeled_net_ev_hr_pct < 0],
    [task ? metric(task.current_bin_share_pct, "%", 1) : "—", r.crowding_exit || task?.crowding_exit ? "KELUAR" : task ? "Dipantau" : "Nggak ada posisi", task?.crowding_exit],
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
    toast(`Posisi paper ${solAmount} SOL dibuka di ${poolObj.symbol}`);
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
    root.innerHTML = `<div class="state-box"><h3>Scan gagal</h3><p>${esc(state.error)}</p><button type="button" class="btn btn-primary" id="retryScan">Coba lagi</button></div>`;
    $("#retryScan")?.addEventListener("click", runScan);
    return;
  }

  const w = state.win;
  const measure = { symbol: r => r.symbol, ratio: r => Math.max(Number(r.fee_binstep_ratio || 0), Number(r.effective_ratio || 0)), breakeven: r => (r.il_breakeven_min > 0 ? r.il_breakeven_min : null),
    volume: r => r[`vol_${w}_usd`], depth: r => r.near_bin3_tvl_usd ?? r.est_active_bin_tvl_usd };
  const rows = state.sort ? sorted(filteredPools(), state.sort, (r, k) => measure[k](r)) : filteredPools();
  const ts = state.screener?.scanned_at ? new Date(state.screener.scanned_at * 1000).toLocaleTimeString("id-ID", { hour: "2-digit", minute: "2-digit" }) : "--";
  const total = state.screener?.pools?.length || 0;
  $("#scanMeta").textContent = `${rows.length} dari ${total} koin, scan ${ts}`;

  if (!rows.length) {
    const title = state.mode === "asym"
      ? "Belum ada koin yang lolos filter"
      : state.mode === "triggers"
        ? "Belum ada sinyal masuk"
        : "Nggak ada koin yang cocok";
    const msg = state.mode === "asym"
      ? "Yang lolos cuma koin dengan fee minimal 1,8× bin step, tanpa pool lebih murah, TVL ≥ $15k, volume 1 jam ≥ $8k, dan balik modal ≤ 25 menit."
      : "Coba lagi nanti atau lihat semua koin.";
    root.innerHTML = `
      <div class="state-box">
        <h3>${esc(title)}</h3>
        <p>${esc(msg)}</p>
        <div class="state-acts">
          <button type="button" class="btn btn-go" id="emptyScanBtn">Scan ulang</button>
          <button type="button" class="btn" id="resetFilterBtn">Lihat semua koin</button>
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
      ? `sekarang ${Number(r.effective_fee_pct).toFixed(1)}%`
      : `${fmtPct(r.ev_edge_pct_per_cross, true)} per lewat`;

    return `
      <tr class="${sel}" data-pool="${esc(r.pool)}">
        <td>
          <div class="pool-name">
            <button type="button" class="pool-select">${esc(r.symbol)}</button>
            ${trigBadge}
            <button type="button" class="btn-ghost watch-btn ${watched ? "watched" : ""}" data-pool="${esc(r.pool)}" aria-label="Pantau ${esc(r.symbol)}" aria-pressed="${watched}">${watched ? "★" : "☆"}</button>
          </div>
          <div class="pool-sub">bin ${r.bin_step_bps / 100}% · fee ${r.base_fee_pct}% · MC ${fmtUsd(r.mcap_usd)}</div>
        </td>
        ${!state.microColumns ? `
        <td>
          <span class="badge badge-${esc(verdict)}">${esc(verdict)}</span>
          <div class="reason-line" title="${esc((r.asym_blocks || []).map(say).join(", "))}">${esc(say(r.verdict_summary))}</div>
        </td>
        <td class="r ${ratioCls}">
          <strong>${bestRatio.toFixed(2)}×</strong>
          <div class="pool-sub">${esc(feeSub)}</div>
        </td>
        <td class="r">
          <strong class="${ilCls}">${minutes(r.il_breakeven_min)}</strong>
          <div class="pool-sub">fee ${Number(r.est_yield_1h_pct).toFixed(1)}%/jam</div>
        </td>
        <td class="r">
          <strong>${fmtUsd(r[volKey])}</strong>
          <div class="pool-sub">fee ${fmtUsd(r[feeKey])}</div>
        </td>
        <td class="r">
          <strong>${fmtUsd(r.near_bin3_tvl_usd ?? r.est_active_bin_tvl_usd)}</strong>
          <div class="pool-sub">porsi lu ${Number(r.your_share_pct || 0).toFixed(1)}%</div>
        </td>
        <td class="r">
          <button type="button" class="btn btn-go quick-farm-btn" data-pool="${esc(r.pool)}" data-sol="0.5">Coba 0.5</button>
        </td>
        ` : microCells(r)}
      </tr>`;
  }).join("");

  root.innerHTML = `
    <div class="tablewrap"><table class="stack">
      <thead>
        <tr>
          ${heads([["symbol", "Koin", "", ""], ...(state.microColumns ? microCols.map(([name, note]) => [null, name, note])
            : [[null, "Cek masuk", "", ""], ["ratio", "Fee ÷ bin", "≥ 1,8× bagus"], ["breakeven", "Balik modal", "fee nutup turun 1 bin"], ["volume", `Volume ${w}`],
              ["depth", "Likuiditas dekat", "± 3 bin"], [null, "Paper"]])], state.sort || [])}
        </tr>
      </thead>
      <tbody>${body}</tbody>
    </table></div>
    ${rows.length < total && state.mode !== "all" ? `<p class="hidden-note">${total - rows.length} koin lain disembunyikan filter. <button type="button" class="link" id="showAll">Lihat semua</button></p>` : ""}`;
  $("#showAll")?.addEventListener("click", () => setMode("all"));
  for (const b of root.querySelectorAll("[data-sort]")) b.addEventListener("click", () => {
    state.sort = nextSort(state.sort || [], b.dataset.sort);
    renderRadar();
    root.querySelector(`[data-sort="${b.dataset.sort}"]`).focus();
  });

  for (const tr of root.querySelectorAll("tbody tr")) {
    tr.addEventListener("click", e => {
      if (e.target.closest(".watch-btn") || e.target.closest(".quick-farm-btn")) return;
      switchView("radar", { pool: tr.dataset.pool });
      $("#detailPane").scrollTop = 0;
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
const minutes = v => (!(v > 0) || v >= 999 ? "—" : v >= 90 ? `${(v / 60).toFixed(1)} jam` : `${v.toFixed(0)} mnt`);

function chartPane(poolObj) {
  const slot = $("#chartSlot");
  if (!slot) return;
  const task = state.tasks.find(t => t.pool === poolObj.pool && t.status !== "CLOSED");
  const bins = Number($("#dBins")?.value) || 1;
  const offset = task ? (task.lower_bin_id + task.upper_bin_id) / 2 - task.active_bin_id : -(bins + 1) / 2;
  renderChart(slot, { pool: poolObj.pool, entry: state.candles[poolObj.pool], step: poolObj.bin_step_bps / 10000, offset, title: task ? "posisi lu" : "rencana" });
}

async function loadCandles(poolObj) {
  const entry = (state.candles[poolObj.pool] ??= {});
  if (state.view !== "radar" || Date.now() - (entry.at || 0) < 60000) return;
  entry.at = Date.now();
  try {
    entry.candles = (await apiJson(`/api/pool/${encodeURIComponent(poolObj.pool)}/candles`)).candles;
    entry.error = null;
  } catch (e) {
    entry.error = e.message;
  }
  if (state.selectedPool === poolObj.pool) chartPane(poolObj);
}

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
  if (state.view !== "radar") return;  // Riset uses the same pane.
  const pane = $("#detailPane");
  delete pane.dataset.item;
  const visible = filteredPools();
  const allPools = state.screener?.pools || [];
  const poolObj = allPools.find(p => p.pool === state.selectedPool) || visible[0] || allPools[0];
  if (!poolObj) {
    pane.innerHTML = `<div class="state-box"><h3>Belum ada koin</h3><p>Scan dulu buat lihat koin.</p></div>`;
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
    <button type="button" class="btn detail-back" id="detailBack">← Kembali ke daftar</button>
    <div class="dh">
      <div class="dh-title">
        <button type="button" class="btn-ghost ${watched ? "watched" : ""}" id="detailWatchBtn" aria-label="Pantau ${esc(poolObj.symbol)}" aria-pressed="${watched}">${watched ? "★" : "☆"}</button>
        <h2>${esc(poolObj.symbol)}</h2>
        <span class="badge badge-${esc(verdict)}">${esc(verdict)}</span>
      </div>
      <button type="button" class="ext-link mono" id="copyPoolBtn" title="Copy alamat pool">${esc(shortAddr)}</button>
    </div>

    <div class="dh-links">
      <a class="ext-link" href="https://app.meteora.ag/dlmm/${encodeURIComponent(poolObj.pool)}" target="_blank" rel="noopener">Meteora ↗</a>
      <a class="ext-link" href="https://dexscreener.com/solana/${encodeURIComponent(poolObj.pool)}" target="_blank" rel="noopener">DexScreener ↗</a>
      ${poolObj.token_mint ? `<a class="ext-link" href="https://gmgn.ai/sol/token/${encodeURIComponent(poolObj.token_mint)}" target="_blank" rel="noopener">GMGN ↗</a>` : ""}
    </div>

    <div class="dstats">
      <div><span>Fee ÷ bin</span><b class="${bestRatio >= 2.0 ? "pos" : ""}">${bestRatio.toFixed(2)}×</b></div>
      <div><span>Balik modal</span><b class="${ilCls}">${minutes(poolObj.il_breakeven_min)}</b></div>
      <div><span>Fee per jam</span><b class="pos">${Number(poolObj.est_yield_1h_pct).toFixed(1)}%</b></div>
      <div><span>± 3 bin</span><b>${fmtUsd(poolObj.near_bin3_tvl_usd)}</b></div>
    </div>

    <div class="chart-box" id="chartSlot"></div>

    <div class="vbox ${esc(verdict)}">
      <div class="vbox-head">
        <span class="lv">${esc(verdict)}</span>
        <span class="vbox-sub">${esc(say(poolObj.verdict_summary))}</span>
      </div>
      <ul class="rs">
        ${checklist.map(c => `<li class="${esc(c.kind)}">${esc(say(c.text))}</li>`).join("")}
      </ul>
    </div>

    ${liveIssues.length ? `<div class="refusal"><b>Cuma bisa paper</b><div>${esc(liveIssues.slice(0, 3).map(say).join(", "))}</div></div>` : ""}

    <form class="launch-box" id="launchForm">
      <h3>Buka posisi</h3>
      ${state.arena?.strategy?.current ? `<div class="lock-row">
        <span class="badge ${lock ? "badge-OPEN" : "badge-SKIP"}">${lock ? "STRATEGI TERKUNCI" : "KUNCI NGGAK DIPAKAI"} ${esc(state.arena.strategy.current.strategy_id)}</span>
        <button type="button" class="btn" id="lockToggle">${lock ? "Pakai setelan gue" : "Pakai yang terkunci"}</button>
        ${lock ? `<span class="muted">Dites di ${lock.params.start_sol} SOL, ${lock.params.bins} bin. Angka lain nggak dihitung sebagai strategi ini.</span>` : ""}</div>` : ""}
      ${lockBlocks.length ? `<div class="refusal"><b>Di luar aturan strategi terkunci</b>${esc(lockBlocks.join(" · "))}</div>` : ""}
      <div class="preset-row" role="group" aria-label="Modal">
        ${[0.25, 0.5, 1, 2].map(v => `<button type="button" class="pill-btn sol-preset ${Number(startSol) === v ? "on" : ""}" data-val="${v}">${v} SOL</button>`).join("")}
      </div>
      <div class="preset-bins" role="group" aria-label="Jumlah bin">
        ${[1, 2, 3].map(b => `<button type="button" class="pill-btn bin-preset ${Number(bins) === b ? "on" : ""}" data-val="${b}">${b} bin</button>`).join("")}
      </div>
      <div class="plan-preview" id="planPreview">
        ${planText(rangePct)}
      </div>
      <label class="check-lbl">
        <input type="checkbox" id="dDryRun" checked ${canLive ? "" : "disabled"} />
        Paper (simulasi)${canLive ? ", matikan buat LIVE" : ""}
      </label>
      <button id="launch" type="submit" class="btn btn-primary btn-block">Coba di paper, ${startSol} SOL</button>
      <button type="button" class="btn btn-block" id="labFromRadar">Cari bin terbaik di Coin Lab</button>

      <details class="adv-box">
        <summary>Atur modal dan batas keluar <span class="mono muted">TP ${base.take_profit_pct ?? "–"}% · SL ${base.stop_loss_pct ?? "–"}%</span></summary>
        <div class="field-row">
          <div class="field"><label for="dSol">Modal (SOL)</label><input class="input" id="dSol" type="number" step="0.01" min="0.01" value="${startSol}" required /></div>
          <div class="field"><label for="dBins">Jumlah bin (1-15)</label><input class="input" id="dBins" type="number" min="1" max="15" value="${bins}" required /></div>
        </div>
        <div class="field-row">
          <div class="field"><label for="dTp">Take profit (%)</label><input class="input" id="dTp" type="number" step="any" value="${base.take_profit_pct ?? ""}" /></div>
          <div class="field"><label for="dSl">Stop loss (%)</label><input class="input" id="dSl" type="number" step="any" value="${base.stop_loss_pct ?? ""}" /></div>
        </div>
        <div class="field-row">
          <div class="field"><label for="dTslTrig">Trailing mulai (%)</label><input class="input" id="dTslTrig" type="number" step="any" value="${base.trailing_stop_trigger_pct ?? ""}" /></div>
          <div class="field"><label for="dTslDrop">Trailing turun (%)</label><input class="input" id="dTslDrop" type="number" step="any" value="${base.trailing_stop_drop_pct ?? ""}" /></div>
        </div>
        <div class="field">
          <label for="dDelay">Jeda sebelum pindah bin (dtk)</label>
          <input class="input" id="dDelay" type="number" min="0" max="600" value="${base.rebalance_delay_sec}" />
        </div>
      </details>
    </form>

    <div class="depth-box" id="depthBox"></div>

    <details class="adv-box">
      <summary>Data mikro <span class="mono muted">${esc(poolObj.confidence || "estimasi")}</span></summary>
      <div class="micro-grid">
        <div><div class="kv-k">Fee efektif</div><div class="kv-v">${metric(poolObj.effective_fee_pct, "%", 3)}</div></div>
        <div><div class="kv-k">Tembok beli</div><div class="kv-v">${metric(poolObj.support_wall_ratio, "×")}</div></div>
        <div><div class="kv-k">Porsi SOL bin aktif</div><div class="kv-v">${metric(poolObj.bin0_sol_share_pct, "%", 1)}</div></div>
        <div><div class="kv-k">Toxicity</div><div class="kv-v">${metric(poolObj.toxicity_score, "/100", 0)}</div></div>
        <div><div class="kv-k">Modal minimal (SOL)</div><div class="kv-v">${metric(poolObj.min_viable_sol, "", 4)}</div></div>
        <div><div class="kv-k">EV bersih per jam</div><div class="kv-v">${metric(poolObj.modeled_net_ev_hr_pct, "%", 3)}</div></div>
      </div>
    </details>`;

  state.formDirty = false;
  // The pane is rebuilt every refresh, so open sections are put back.
  pane.querySelectorAll("details").forEach((d, i) => {
    d.open = state.opened.has(i);
    d.addEventListener("toggle", () => (d.open ? state.opened.add(i) : state.opened.delete(i)));
  });
  $("#detailBack").addEventListener("click", () => switchView("radar"));
  chartPane(poolObj);
  loadCandles(poolObj);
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
    try { await navigator.clipboard.writeText(poolObj.pool); toast("Alamat pool ke-copy"); }
    catch { toast(poolObj.pool); }
  });

  const syncLaunchBtn = () => {
    const paper = $("#dDryRun").checked;
    const s = $("#dSol").value || "0.5";
    $("#launch").className = "btn btn-block " + (paper ? "btn-primary" : "btn-danger");
    $("#launch").textContent = paper ? `Coba di paper, ${s} SOL` : `Buka LIVE, ${s} SOL asli`;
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
      $("#planPreview").textContent = planText(rp);
      depthPane(poolObj.pool);
      chartPane(poolObj);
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
    $("#planPreview").textContent = planText(rp);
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
      toast(`Posisi dibuka di ${poolObj.symbol}`);
      switchView("farmer");
      await refreshAll();
    } catch (err) {
      toast(err.message);
    }
  });
}

const planText = drop => `SOL ditaruh sampai ${drop}% di bawah harga, tanpa swap. Rent sekitar 0.042 SOL, balik waktu ditutup.`;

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
    root.innerHTML = `<div class="state-box"><h3>Belum ada posisi</h3><p>Pilih koin dulu, terus coba di paper.</p><button type="button" class="btn btn-primary" id="goRadarBtn">Cari koin</button></div>`;
    $("#goRadarBtn")?.addEventListener("click", () => switchView("radar"));
    return;
  }

  root.innerHTML = `<div class="task-list">${rows.map(t => {
    const closed = t.status === "CLOSED";
    const actionable = !closed && t.status !== "requires_attention";
    const running = t.status === "RUNNING";
    const sideBadge = t.side === "BID_SOL"
      ? `<span class="badge badge-bid">SOL di bawah harga</span>`
      : `<span class="badge badge-ask">Token di atas harga</span>`;
    const pnlCls = t.pnl_sol > 0 ? "pos" : t.pnl_sol < 0 ? "neg" : "";
    const tokCls = t.token_delta_pct >= 0 ? "pos" : "neg";
    const lastEv = (t.events || [])[0];
    return `
      <article class="task-row">
        <div class="task-head">
          <div class="task-title">
            <strong>${esc(t.symbol)}</strong>
            ${running ? "" : `<span class="badge ${closed ? "badge-SKIP" : "badge-ask"}">${esc({ CLOSED: "DITUTUP", PAUSED: "DIPAUSE", requires_attention: "PERLU DICEK" }[t.status] || t.status)}</span>`}
            ${sideBadge}
            <span class="badge ${t.dry_run ? "badge-info" : "badge-danger"}">${t.dry_run ? "PAPER" : "LIVE, SOL ASLI"}</span>
            ${t.in_flight ? '<span class="badge badge-CAREFUL">TX DIPROSES</span>' : ""}
            ${t.strategy_id ? `<span class="badge badge-OPEN">${esc(t.strategy_id)}</span>` : ""}
            ${t.simulated ? '<span class="badge badge-SKIP">SIMULASI</span>' : ""}
            <span class="muted mono">${t.bins} bin × ${t.bin_step_bps / 100}% · fee ${t.base_fee_pct}% · #${esc(t.task_id)}</span>
          </div>
          <div class="task-actions">
            ${running && t.dry_run ? `<button type="button" class="btn btn-go act-sim" data-id="${esc(t.task_id)}">Simulasi 1 putaran</button>` : ""}
            ${actionable ? `<button type="button" class="btn act-topup" data-id="${esc(t.task_id)}">+ SOL</button>` : ""}
            ${actionable ? `<button type="button" class="btn act-toggle" data-id="${esc(t.task_id)}" data-run="${running}">${running ? "Pause" : "Lanjut"}</button>` : ""}
            ${actionable ? `<button type="button" class="btn btn-danger act-close" data-id="${esc(t.task_id)}" data-live="${!t.dry_run}">Tutup</button>` : ""}
          </div>
        </div>
        ${t.crowding_exit ? '<strong class="warn">Keluar karena bin kerebut</strong>' : ""}
        ${renderBinViz(t)}
        <div class="muted mono">Porsi bin ${metric(t.initial_bin_share_pct, "%")} → ${metric(t.current_bin_share_pct, "%")} · Rent ketahan ${metric(t.rent_locked_sol, " SOL", 5)}</div>
        <div class="task-grid">
          <div><div class="kv-k">Untung/rugi bersih</div><div class="metric-val ${pnlCls}">${fmtSol(t.pnl_sol, true)} SOL (${fmtPct(t.pnl_pct, true)})</div></div>
          <div><div class="kv-k">Nilai sekarang</div><div class="metric-val">${Number(t.liquidity_sol_eq).toFixed(4)} <span class="muted">/ ${Number(t.initial_sol).toFixed(3)}</span></div></div>
          <div><div class="kv-k">Fee terkumpul</div><div class="metric-val pos">${Number(t.fees_earned_sol).toFixed(4)} SOL</div></div>
          <div><div class="kv-k">Harga token · pindah bin</div><div class="metric-val"><span class="${tokCls}">${fmtPct(t.token_delta_pct, true)}</span> · ${t.rebalance_count}×</div></div>
        </div>
        <div class="task-foot">
          <span class="mono">TP ${t.take_profit_pct ?? "--"}% · SL ${t.stop_loss_pct ?? "--"}% · Trailing ${t.trailing_stop_drop_pct ?? "--"}% dari ${t.trailing_stop_trigger_pct ?? "--"}% · Biaya tx ${Number(t.tx_costs_sol).toFixed(5)}</span>
          <span>${lastEv ? esc(lastEv.msg) : ""}</span>
        </div>
      </article>`;
  }).join("")}</div>`;

  for (const b of root.querySelectorAll(".act-sim")) {
    b.addEventListener("click", async () => {
      const r = await apiJson(`/api/tasks/${b.dataset.id}/simulate`, { method: "POST", body: JSON.stringify({ direction: "pingpong" }) });
      toast(`Putaran: ${r.action}`);
      await refreshAll();
    });
  }
  for (const b of root.querySelectorAll(".act-topup")) {
    b.addEventListener("click", async () => {
      const amt = window.prompt("Tambah berapa SOL? (min 0.01)", "0.25");
      if (!amt) return;
      await apiJson(`/api/tasks/${b.dataset.id}/topup`, { method: "POST", body: JSON.stringify({ amount_sol: Number(amt) }) });
      toast(`+${amt} SOL masuk antrean`);
      await refreshAll();
    });
  }
  for (const b of root.querySelectorAll(".act-toggle")) {
    b.addEventListener("click", async () => {
      const act = b.dataset.run === "true" ? "pause" : "resume";
      await apiJson(`/api/tasks/${b.dataset.id}/${act}`, { method: "POST" });
      toast(act === "pause" ? "Posisi dipause" : "Posisi lanjut");
      await refreshAll();
    });
  }
  for (const b of root.querySelectorAll(".act-close")) {
    b.addEventListener("click", async () => {
      if (b.dataset.live === "true" && !window.confirm("Tutup posisi LIVE ini? Transaksinya asli.")) return;
      await apiJson(`/api/tasks/${b.dataset.id}/close`, { method: "POST", body: JSON.stringify({ reason: "Manual close" }) });
      toast("Posisi ditutup, hasilnya ada di Riwayat");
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
      <div class="pool-sub">Fee ${Number(r.fees_earned_sol).toFixed(3)} · ${r.rebalance_count}× pindah</div>
      <div class="pool-sub">${esc(r.close_reason)}</div>
    </div>`).join("");

  root.innerHTML = `
    <div class="tablewrap">
      <table class="stack">
        <thead>
          <tr>
            <th>Aturan keluar</th>
            <th class="r">Untung</th>
            <th class="r">Rata-rata</th>
            <th class="r">Tanpa yang terbaik</th>
            <th class="r">Turun terdalam</th>
            <th class="r">Biaya swap + pajak</th>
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
  const line = (name, x = {}) => `${name}: ${x.total_tasks || 0} ditutup, ${Number(x.win_rate_pct || 0).toFixed(0)}% untung, ${fmtSol(x.total_pnl_sol, true)} SOL`;
  $("#journalSummary").textContent = s.live?.total_tasks ? `${line("Paper", s.paper)}. ${line("Live", s.live)}` : line("Paper", s.paper);

  if (!entries.length) {
    root.innerHTML = `<div class="state-box"><h3>Belum ada riwayat</h3><p>Posisi yang sudah ditutup muncul di sini.</p></div>`;
    return;
  }

  root.innerHTML = `
    <div class="tablewrap"><table class="stack">
      <thead>
        <tr><th>Koin</th><th class="r">Modal</th><th class="r">Fee</th><th class="r">Hasil bersih</th><th class="r">Pindah bin</th><th>Alasan keluar</th></tr>
      </thead>
      <tbody>
        ${entries.map(e => `
          <tr>
            <td><strong>${esc(e.symbol)}</strong> <span class="badge ${e.dry_run ? "badge-info" : "badge-danger"}">${e.dry_run ? "PAPER" : "LIVE"}</span>${e.simulated ? ' <span class="badge">SIMULASI</span>' : ""}</td>
            <td class="r">${Number(e.initial_sol).toFixed(3)}</td>
            <td class="r pos">${Number(e.fees_sol).toFixed(4)}</td>
            <td class="r ${e.pnl_sol >= 0 ? "pos" : "neg"}"><strong>${fmtSol(e.pnl_sol, true)}</strong> (${fmtPct(e.pnl_pct, true)})</td>
            <td class="r">${e.rebalance_count}×</td>
            <td class="wrap">${esc(say(e.close_reason))}</td>
          </tr>`).join("")}
      </tbody>
    </table></div>`;
}

function renderFeed() {
  const list = $("#actList");
  if (!state.feed.length) {
    list.innerHTML = `<div class="act-row"><span class="muted">Belum ada aktivitas</span></div>`;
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
    toast("Scan selesai");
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
    state.study = study;
    state.backlog = backlog;
    renderStudy(study);
    showHome();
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
document.addEventListener("click", e => {
  const b = e.target.closest(".top [data-view], .subnav [data-view], [data-group]");
  if (b) switchView(b.dataset.view || GROUPS[b.dataset.group][0][0]);
});
// On a phone each row becomes a card, so every cell carries its column name.
new MutationObserver(() => {
  for (const td of $$("table.stack tbody td:not([data-label])")) td.dataset.label = td.closest("table").tHead.rows[0].cells[td.cellIndex]?.dataset.name ?? td.closest("table").tHead.rows[0].cells[td.cellIndex]?.firstChild?.textContent.trim() ?? "";
}).observe(document.body, { childList: true, subtree: true });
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
  $("#columnToggle").textContent = state.microColumns ? "Tampilan biasa" : "Data mikro";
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
  $("#stressOutput").textContent = "Lagi diuji…";
  try {
    const res = await apiJson("/api/backtest", { method: "POST", body: JSON.stringify({ mode: "stress" }) });
    const wf = res.walk_forward || {};
    $("#stressOutput").textContent = `Data buatan · ${res.validation_status} · ${Object.keys(res.loto || {}).length} koin · P95 DD ${metric(wf.p95_drawdown_pct, "%")} · P99 DD ${metric(wf.p99_drawdown_pct, "%")}`;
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
    toast("Pengaturan disimpan");
    await refreshAll();
  } catch (err) {
    toast(err.message);
  }
});

$("#btnResetSettings").addEventListener("click", async () => {
  await apiJson("/api/settings/reset", { method: "POST" });
  toast("Pengaturan balik ke awal");
  await refreshAll();
});

window.addEventListener("keydown", e => {
  if (e.target.matches("input,select,textarea")) return;
  if (e.metaKey || e.ctrlKey || e.altKey || document.querySelector("dialog[open]")) return;
  if (e.key === "/") { e.preventDefault(); switchView("radar"); $("#qSearch").focus(); }
  const group = Object.values(GROUPS)[Number(e.key) - 1];
  if (group) switchView(group[0][0]);
  if (e.key === "Escape") {
    $("#actPanel").classList.add("hidden");
    if (document.body.classList.contains("detail-open")) switchView(state.view);
  }
});

initArena({ api: apiJson, notify: toast, refresh: refreshAll });
const openItem = (view, item) => switchView(view, { pool: item });
initStudy({ api: apiJson, notify: toast, refresh: refreshAll, open: openItem });
initLab({ api: apiJson, notify: toast, refresh: refreshAll, open: openItem });
$("#detailPane").addEventListener("click", e => { if (e.target.closest("[data-back]")) switchView(state.view); });
initBacklog({ api: apiJson, notify: toast, refresh: refreshAll, currentView: () => state.view, previousView: () => state.previousView || "" });
window.addEventListener("popstate", route);
route();
refreshAll();
setInterval(() => { if (!document.hidden) refreshAll(); }, 10000);

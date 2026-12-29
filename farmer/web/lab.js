// Coin Lab: every way to place a bin, side by side on one coin, and compiled over all coins tested so far.
import { esc } from "./depth.js?v=3";
import { say } from "./words.js?v=2";
import { copyText } from "./backlog.js?v=3";
import { bars, figures, heads, nextSort, pane, pct, segment, showPlot, sorted, tone, when } from "./split.js?v=1";

const $ = sel => document.querySelector(sel);
let api, notify, refresh, open, last;
const view = { mode: "coins", item: null, lane: null, coinSort: ["started_at", -1], methodSort: ["median_pct", -1], charts: {} };

const MODE = { flip: "Balik jual", swap: "Swap ke SOL" };
const PLACE = { 1: "bin −1", 2: "bin −2", 3: "bin −3", wide: "bin −1 sampai −3" };
const FIXED = ["flip", "swap"].flatMap(m => Object.keys(PLACE).map(p => `${m}-${p}`));
const METHODS = ["auto", ...FIXED];
const HOLD = { "hold-4": "Hold maks 4 jam", "hold-24": "Hold maks 24 jam", "hold-none": "Hold tanpa batas" };
const VERDICT = {
  "too few coins": ["badge-SKIP", "Data kurang"], unclear: ["badge-SKIP", "Belum jelas"], "leaning profit": ["badge-CAREFUL", "Condong untung"], "clear profit": ["badge-OPEN", "Jelas untung"],
  "leaning loss": ["badge-CAREFUL", "Condong rugi"], "clear loss": ["badge-danger", "Jelas rugi"],
};

function name(key) {
  if (key === "auto") return "AUTO";
  if (HOLD[key]) return HOLD[key];
  const [mode, place] = key.split("-");
  return `${MODE[mode]} · ${PLACE[place]}`;
}
function how(key) {
  if (key === "auto") return "Setengah jam pertama cuma ngamatin. Setelah itu ikut cara yang paling untung sejam terakhir, dan pegang SOL kalau semuanya rugi.";
  if (HOLD[key]) return "Balik jual di bin −1. Take profit dan trailing mati, stop loss tetap jalan, jadi yang beda cuma lama hold.";
  const [mode, place] = key.split("-");
  const where = place === "wide" ? "SOL dibagi ke tiga bin tepat di bawah harga." : `Semua SOL ditaruh ${place} bin di bawah harga.`;
  return `${where} ${mode === "flip" ? "Kalau kebeli dan harga lewat, koinnya dipasang jual di atas harga, tanpa swap." : "Kalau kebeli dan harga lewat, koinnya langsung di-swap ke SOL, terus pasang beli lagi."}`;
}
const top = run => FIXED.map(k => [k, run.nets[k]]).reduce((a, b) => (b[1] > a[1] ? b : a));
const hours = h => (h < 48 ? `${h.toFixed(1)} jam` : `${(h / 24).toFixed(1)} hari`);
const status = r => (r.running ? "lagi jalan" : "selesai") + (r.measured ? "" : " · fee lama");

// ---------------------------------------------------------------- list
function strip(h) {
  const best = h.methods.find(m => m.key !== "auto" && m.n), auto = h.methods.find(m => m.key === "auto");
  const live = h.runs.filter(r => r.running).length;
  return figures([
    ["Koin dibandingkan", h.coins, `${live} lagi jalan, ${h.runs.length} pernah dites`],
    ["Cara tetap terbaik", best ? name(best.key) : "—", best ? `median ${pct(best.median_pct)}` : `nunggu tes minimal ${h.min_hours} jam`, "words"],
    ["Untung pakai cara itu", best ? `${best.win_pct}%` : "—", best ? `dari ${best.n} koin` : ""],
    ["AUTO", auto?.n ? pct(auto.median_pct) : "—", auto?.n ? `median, ${auto.win_pct}% koin untung` : "", tone(auto?.median_pct)],
  ]);
}

function notes(h) {
  const out = [];
  if (h.coins && h.coins < h.min_coins) out.push(`Baru ${h.coins} koin. Kesimpulan mulai keluar di ${h.min_coins} koin.`);
  if (h.unmeasured) out.push(`${h.unmeasured} tes lama nggak ikut dihitung karena fee-nya dulu kekecilan. Tes ulang koinnya kalau mau dibandingin.`);
  if (h.short) out.push(`${h.short} tes belum ${h.min_hours} jam, jadi belum dihitung.`);
  return out.length ? `<p class="strip-note">${out.join(" ")}</p>` : "";
}

const COIN_COLS = [["symbol", "Koin", "", ""], ["auto", "AUTO", "", "r"],
  ...["flip", "swap"].flatMap(m => ["1", "2", "3", "wide"].map(p => [`${m}-${p}`, `${m === "flip" ? "Jual" : "Swap"} ${p === "wide" ? "lebar" : `−${p}`}`, "", "r cell"])), ["best", "Terbaik", "", "r phone"]];

function coinTable(h) {
  const value = (r, k) => (k === "symbol" ? r.symbol : k === "started_at" ? r.started_at + (r.running ? 1e10 : 0) : k === "best" ? top(r)[1] : r.nets[k]);
  const twin = r => h.runs.some(x => x.symbol === r.symbol && x.pool !== r.pool);
  const row = r => {
    const [best, net] = top(r);
    const cell = k => `<td class="r cell ${tone(r.nets[k])}${k === best && tone(net) === "pos" ? " win" : ""}">${pct(r.nets[k], 1)}</td>`;
    return `<tr data-id="c:${esc(r.id)}" class="${view.item === `c:${r.id}` ? "selected" : ""}"><td><button type="button" class="pool-select">${esc(r.symbol)}</button><div class="pool-sub">${twin(r) ? `${esc(r.pool.slice(0, 4))} · ` : ""}${hours(r.hours)} · ${status(r)}</div></td>
      <td class="r ${tone(r.nets.auto)}"><strong>${pct(r.nets.auto, 1)}</strong></td>${FIXED.map(cell).join("")}<td class="r phone ${tone(net)}">${pct(net, 1)}<div class="pool-sub">${name(best)}</div></td></tr>`;
  };
  return `<div class="tablewrap"><table class="stack"><thead><tr>${heads(COIN_COLS, view.coinSort)}</tr></thead><tbody>${sorted(h.runs, view.coinSort, value).map(row).join("")}</tbody></table></div>
    <p class="hidden-note">Hasil dalam persen modal, sudah kepotong biaya keluar. Kotak hijau itu cara terbaik di koin itu, dan dipilih belakangan. Yang bisa ditiru cuma AUTO.</p>`;
}

const METHOD_COLS = [["name", "Cara", "", ""], ["median_pct", "Median"], ["mean_pct", "Rata-rata"], ["win_pct", "Koin untung"], ["best_on", "Juara di"], ["worst_pct", "Paling rugi"], ["fees_pct", "Fee"], [null, "Kesimpulan", "", ""]];

function methodTable(h) {
  if (!h.coins) return `<div class="state-box"><h3>Belum ada yang bisa dibandingin</h3><p>Koin mulai dihitung setelah dites ${h.min_hours} jam. Makin banyak koin, makin kelihatan cara mana yang konsisten.</p></div>`;
  const row = m => `<tr data-id="m:${m.key}" class="${view.item === `m:${m.key}` ? "selected" : ""}"><td><button type="button" class="pool-select">${name(m.key)}</button></td>
    <td class="r ${tone(m.median_pct)}"><strong>${pct(m.median_pct)}</strong></td><td class="r ${tone(m.mean_pct)}">${pct(m.mean_pct)}</td><td class="r">${m.win_pct}%</td>
    <td class="r">${m.key === "auto" ? "—" : `${m.best_on} koin`}</td><td class="r ${tone(m.worst_pct)}">${pct(m.worst_pct)}</td><td class="r">${pct(m.fees_pct)}</td>
    <td><span class="badge ${VERDICT[m.verdict][0]}">${VERDICT[m.verdict][1]}</span></td></tr>`;
  return `<div class="tablewrap"><table class="stack"><thead><tr>${heads(METHOD_COLS, view.methodSort)}</tr></thead><tbody>${sorted(h.methods, view.methodSort, (m, k) => (k === "name" ? name(m.key) : m[k])).map(row).join("")}</tbody></table></div>`;
}

// ---------------------------------------------------------------- detail
function economics(c) {
  if (c.fee_pct == null) return "Nunggu data on-chain.";
  if (c.swap_cost_pct == null) return `Sekali lewat dapat ${c.fee_pct.toFixed(2)}%. Harga swap lagi nggak kebaca, jadi dihitung pakai fee pool ini.`;
  const cost = Math.max(0, c.swap_cost_pct), edge = c.fee_pct - cost - c.bin_step_pct;
  return `Sekali lewat dapat ${c.fee_pct.toFixed(2)}%. Swap balik kena ${cost.toFixed(2)}%, dan turun satu bin rugi sekitar ${c.bin_step_pct.toFixed(2)}%. `
    + `Jadi cara swap ${edge >= 0 ? "untung" : "rugi"} ${Math.abs(edge).toFixed(2)}% tiap harga turun, belum gas.`;
}

function autoLine(c) {
  if (!c.running) return "Tes sudah berhenti.";
  if (c.warmup_left_sec) return `AUTO mulai ${Math.ceil(c.warmup_left_sec / 60)} menit lagi, setelah ngamatin semua cara.`;
  if (!c.leader) return "AUTO pegang SOL dulu. Nggak ada cara yang untung sejam terakhir.";
  return `AUTO lagi ngikut ${name(c.leader)}, sudah ${c.switches}× ganti.`;
}

function stand(l) {
  if (!l?.side) return "Pegang SOL";
  return `${l.side === "BID_SOL" ? "Beli" : "Jual"} di ${l.from_active.map(o => (o > 0 ? `+${o}` : o)).join(", ")}`;
}

async function loadChart(run) {
  const kept = view.charts[run.id];
  if (kept && (kept.loading || !run.running && !kept.live || Date.now() - kept.at < 20000)) return;
  view.charts[run.id] = { ...kept, loading: true, at: Date.now() };
  try {
    view.charts[run.id] = { data: await api(`/api/lab/coin?id=${encodeURIComponent(run.id)}`), at: Date.now(), live: run.running };
  } catch (err) {
    view.charts[run.id] = { data: kept?.data, error: err.message, at: Date.now(), live: true };
  }
  if (view.item === `c:${run.id}`) renderPane();
}

function coinPane(run) {
  const live = last.coins.find(c => c.id === run.id);
  const lane = view.lane && view.lane in run.nets ? view.lane : (view.lane = live ? (live.leader || top(run)[0]) : top(run)[0]);
  const l = live && [...live.lanes, ...live.holds].find(x => x.key === lane);
  const entry = view.charts[run.id] || {}, data = entry.data;
  const closed = (data?.cycles || []).filter(c => c.lane === lane);
  const sum = k => closed.reduce((a, c) => a + c[k], 0);
  const id = esc(run.id);
  const body = pane(`c:${run.id}`, run.symbol, `${hours(run.hours)}, ${run.running ? "lagi jalan" : "selesai"} · paper ${run.size_sol} SOL per cara`,
    `<a class="ext-link" href="https://app.meteora.ag/dlmm/${esc(run.pool)}" target="_blank" rel="noopener">Meteora ↗</a>${!live ? "" : live.running ? `<button type="button" class="btn btn-danger lab-stop" data-id="${id}">Stop dan tutup</button>` : `<button type="button" class="btn lab-remove" data-id="${id}">Hapus dari lab</button>`}`);
  const keys = Object.keys(run.nets);
  const curve = data?.lanes?.[lane]?.curve?.map(p => [p[0], (100 * p[1]) / run.size_sol])
    || closed.reduceRight((a, c) => [...a, [c.closed_at, (a[a.length - 1]?.[1] || 0) + c.net_pct]], [[run.started_at, 0]]);
  // Slots for the charts are filled after the markup, because a chart needs its real width.
  body.innerHTML = `
    ${live?.warnings.length ? `<div class="refusal"><b>Hati-hati</b>${esc(live.warnings.map(say).join(" "))}</div>` : ""}
    ${run.measured ? "" : `<div class="refusal"><b>Fee-nya kekecilan</b>Tes ini mulai sebelum fee dibaca langsung dari chain, jadi nggak ikut dibandingin.</div>`}
    ${live ? `<p class="pane-text"><strong>${autoLine(live)}</strong></p>` : ""}
    <div class="pane-sec"><h3>${name(lane)}</h3><p class="muted">${how(lane)}</p></div>
    ${figures([
      ["Hasil", pct(run.nets[lane]), "kalau ditutup sekarang", tone(run.nets[lane])], ["Fee masuk", pct(run.fees[lane]), "dari modal"],
      ["Biaya", pct(l ? (-100 * l.costs_sol) / run.size_sol : -sum("costs_pct")), "gas, swap, pajak"], ["Posisi", live ? stand(l) : "Ditutup", l?.last_exit ? `terakhir: ${esc(say(l.last_exit))}` : "", "words"],
      ["Pindah bin", `${l ? l.rebalances : sum("moves")}×`, l ? `${l.swaps}× swap` : ""], ["Posisi untung", l ? `${l.wins}/${l.cycles}` : `${closed.filter(c => c.net_pct > 0).length}/${closed.length}`, l?.excluded ? `${l.excluded} datanya bolong` : "dari yang sudah ditutup"],
    ], "three")}
    <div class="pane-sec"><div class="chart-head"><h3>Harga dan posisi bin</h3><span class="legend"><i class="k-bid"></i>beli <i class="k-ask"></i>jual</span></div><div class="plot" id="labPrice"></div></div>
    <div class="pane-sec"><h3>Jalannya hasil</h3><div class="plot" id="labEquity"></div></div>
    <div class="pane-sec"><h3>Semua cara di koin ini</h3>${bars(keys.filter(k => !HOLD[k]).sort((a, b) => run.nets[b] - run.nets[a]).map(k => ({ key: k, name: name(k), value: run.nets[k] })), lane)}
      ${keys.some(k => HOLD[k]) ? `<h3>Tes lama hold</h3>${bars(keys.filter(k => HOLD[k]).map(k => ({ key: k, name: HOLD[k], value: run.nets[k] })), lane)}` : ""}
      ${live ? `<p class="muted">${economics(live)}</p>` : ""}</div>
    ${closed.length ? `<div class="pane-sec"><h3>Posisi yang sudah ditutup</h3><ul class="log">${closed.slice(0, 20).map(c => `<li><span>${when(c.closed_at)}<small>${esc(say(c.reason))} · ${c.moves}× pindah</small></span><b class="${tone(c.net_pct)}">${pct(c.net_pct)}</b></li>`).join("")}</ul></div>` : ""}`;
  if (entry.error && !data) $("#labPrice").innerHTML = `<p class="muted">Grafik nggak kebaca: ${esc(entry.error)}</p>`;
  else if (!data) $("#labPrice").innerHTML = `<p class="muted">Memuat grafik…</p>`;
  else if (!data.prices.length && !run.running) $("#labPrice").innerHTML = `<p class="muted">Harga koin ini belum direkam waktu dites.</p>`;
  else showPlot($("#labPrice"), { line: data.prices, rects: data.lanes[lane]?.ranges || [], label: `Harga ${run.symbol} dalam SOL` });
  if (data) showPlot($("#labEquity"), { line: curve, zero: 0, fmt: v => pct(v, 1), label: `Hasil ${name(lane)}`, height: 150, kind: "net" });
  loadChart(run);
}

function methodPane(key) {
  const h = last.history, m = h.methods.find(x => x.key === key), runs = h.runs.filter(r => r.counted);
  const body = pane(`m:${key}`, name(key), m.n ? `${m.n} koin, tes paling lama per koin` : "Belum ada koin");
  body.innerHTML = `<p class="pane-text">${how(key)}</p>
    ${m.n ? figures([["Median", pct(m.median_pct), "", tone(m.median_pct)], ["Rata-rata", pct(m.mean_pct), "", tone(m.mean_pct)], ["Koin untung", `${m.win_pct}%`], ["Fee masuk", pct(m.fees_pct), "median"],
      ["Paling rugi", pct(m.worst_pct), "", tone(m.worst_pct)], ["Kesimpulan", VERDICT[m.verdict][1], "", "words"]], "three") : ""}
    ${key === "auto" ? "" : `<p class="pane-text muted">Cara tetap dibandingin setelah kejadian, jadi angkanya kebagusan. Makin banyak koin, makin bisa dipercaya.</p>`}
    <div class="pane-sec"><h3>Hasil per koin</h3>${bars(runs.map(r => ({ name: r.symbol, value: r.nets[key] })).sort((a, b) => b.value - a.value))}</div>`;
}

function renderPane() {
  const h = last.history, run = h.runs.find(r => `c:${r.id}` === view.item);
  if (run) coinPane(run);
  else if (view.item?.startsWith("m:")) methodPane(view.item.slice(2));
  else pane("lab-empty", "Coin Lab", "Pilih koin atau cara di daftar.").innerHTML = "";
}

export function renderLab(data, pools, item) {
  if (data) last = data;
  if (pools) hydratePicker(pools);
  if (item !== undefined) { if (item !== view.item) view.lane = null; view.item = item; if (item) view.mode = item.startsWith("m:") ? "methods" : "coins"; }
  if (!last || $("#view-lab").hidden) return;
  const h = last.history, focus = document.activeElement?.closest?.("#labRoot button, #detailPane button");
  const again = focus && (focus.dataset.lane ? `#detailPane [data-lane="${focus.dataset.lane}"]` : focus.dataset.sort ? `#labRoot [data-sort="${focus.dataset.sort}"]` : focus.dataset.v ? `#labRoot [data-v="${focus.dataset.v}"]` : focus.closest("tr") ? `#labRoot tr[data-id="${focus.closest("tr").dataset.id}"] button` : null);
  if (!view.item || view.item.startsWith("c:") && !h.runs.some(r => `c:${r.id}` === view.item)) view.item = h.runs.length ? (view.mode === "coins" ? `c:${sorted(h.runs, ["x", -1], r => r.started_at + (r.running ? 1e10 : 0))[0].id}` : `m:${h.methods[0].key}`) : null;
  $("#labNote").textContent = `${last.coins.length} dari ${last.max_coins} tempat kepakai`;
  $("#labRoot").innerHTML = `
    ${last.error ? `<div class="refusal" role="alert"><b>Coin Lab nggak bisa jalan</b>${esc(last.error)}</div>` : ""}
    ${last.feed_error && last.coins.some(c => c.running) ? `<div class="refusal"><b>Data lagi bermasalah</b>${esc(last.feed_error)}</div>` : ""}
    ${h.runs.length ? `${strip(h)}${notes(h)}<div class="bar filters">${segment("mode", [["coins", "Per koin"], ["methods", "Per cara"]], view.mode, "Lihat")}<span class="spacer"></span><button type="button" class="btn" data-copy>Copy laporan</button></div>${view.mode === "coins" ? coinTable(h) : methodTable(h)}`
      : `<div class="state-box"><h3>Pilih koin buat dites</h3><p>Delapan cara naruh bin jalan bareng di data live yang sama. Setelah 30 menit, AUTO ngikut yang terbaik sejam terakhir. Hasil semua koin dikumpulin di sini, biar kelihatan cara mana yang konsisten.</p></div>`}`;
  renderPane();
  if (again) document.querySelector(again)?.focus({ preventScroll: true });
}

function hydratePicker(pools) {
  const select = $("#labPool");
  if (document.activeElement === select) return;  // Never change an open menu.
  const keep = select.value;
  select.innerHTML = pools.map(p => `<option value="${esc(p.pool)}">${esc(p.symbol)} · bin ${p.bin_step_bps / 100}% · fee ${p.base_fee_pct}% · ${esc(p.pool.slice(0, 4))}</option>`).join("");
  if (pools.some(p => p.pool === keep)) select.value = keep;
}

async function act(path, body, message) {
  try {
    const done = await api(path, { method: "POST", body: JSON.stringify(body) });
    notify(message);
    if (path === "/api/lab/start") Object.assign(view, { mode: "coins", item: `c:${done.id}`, lane: null });
    await refresh();
  } catch (err) {
    notify(err.message);
  }
}

export const startLab = (pool, size) => act("/api/lab/start", { pool, size_sol: size }, "Coin Lab mulai jalan di paper");

export function initLab(tools) {
  ({ api, notify, refresh, open } = tools);
  $("#labForm").addEventListener("submit", e => {
    e.preventDefault();
    startLab($("#labPool").value, Number($("#labSize").value));
  });
  $("#labRoot").addEventListener("click", async e => {
    if (!e.target.closest("[data-copy]")) return;
    try {
      const { report } = await api("/api/lab/report");
      $("#labReport").hidden = false;
      await copyText(report, $("#labReport"));
    } catch (err) { notify(err.message); }
  });
  $("#labRoot").addEventListener("click", e => {
    const sort = e.target.closest("[data-sort]")?.dataset.sort, mode = e.target.closest("[data-v]")?.dataset.v, row = e.target.closest("tr[data-id]");
    if (sort) { const key = view.mode === "coins" ? "coinSort" : "methodSort"; view[key] = nextSort(view[key], sort); renderLab(); }
    else if (mode) { view.mode = mode; view.item = null; renderLab(); }
    else if (row) open("lab", row.dataset.id);
  });
  $("#detailPane").addEventListener("click", e => {
    if ($("#view-lab").hidden) return;
    const lane = e.target.closest("[data-lane]"), b = e.target.closest(".lab-stop, .lab-remove");
    if (lane) { view.lane = lane.dataset.lane; renderLab(); $("#detailPane").scrollTop = 0; }
    else if (b?.matches(".lab-stop")) act("/api/lab/stop", { id: b.dataset.id }, "Semua posisi paper lagi ditutup");
    else if (b) act("/api/lab/remove", { id: b.dataset.id }, "Tempatnya kosong lagi. Hasilnya tetap ada di daftar.");
  });
}

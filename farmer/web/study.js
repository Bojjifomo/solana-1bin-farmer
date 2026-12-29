// Model Study: one fixed strategy on many coins, and which kinds of coin suit it.
import { esc } from "./depth.js?v=3";
import { copyText } from "./backlog.js?v=3";

import { bars, figures, heads, nextSort, pane, pct, segment, sorted, tone, when } from "./split.js?v=1";

const $ = sel => document.querySelector(sel);
let api, notify, refresh, open, last;
const view = { mode: "methods", item: null, sort: { methods: ["median_pct", -1], coins: ["started_at", -1], traits: ["p", 1] }, coins: null, asked: -1 };
export { pct };
const VERDICT = { clear: ["badge-OPEN", "Jelas"], leaning: ["badge-CAREFUL", "Condong"], "no difference": ["badge-SKIP", "Nggak ngaruh"], "too few coins": ["badge-SKIP", "Data kurang"], base: ["badge-info", "Patokan"] };
const METHOD = {
  base: ["Model wallet", "stop loss 10%, masuk lagi"], once: ["Sekali jalan", "keluar sekali, selesai"], tight: ["Stop loss 5%", "keluar sekali, selesai"],
  take: ["Ambil untung 3%", "keluar sekali, selesai"], swap: ["Swap ke SOL", "waktu keluar range"], far: ["Jaga jarak", "2 bin di bawah harga"], wide: ["Lebar 3 bin", "modal dibagi tiga"],
};
const TRAIT = {
  swing_5m_pct: "Gerak rata-rata per 5 menit", move_1h_pct: "Besar gerak 1 jam", trend_1h_pct: "Naik atau turun 1 jam", trend_15m_pct: "Naik atau turun 15 menit",
  off_high_pct: "Jarak dari harga tertinggi 1 jam", age_h: "Umur pool", mcap_usd: "Market cap", tvl_usd: "TVL pool", vol_tvl_1h_pct: "Volume 1 jam ÷ TVL",
  fee_ratio: "Fee ÷ bin step", share_pct: "Porsi kita di bin masuk", wall_ratio: "Tembok beli di bawah bin",
};
const badge = v => `<span class="badge ${VERDICT[v][0]}">${VERDICT[v][1]}</span>`;
const elapsed = c => (Date.now() / 1000 - c.started_at) / 3600;
const net = c => (100 * c.lanes[0].net_sol) / c.size_sol;
const big = v => (v >= 1e6 ? `$${(v / 1e6).toFixed(1)}M` : `$${Math.round(v / 1e3)}K`);

function amount(key, v) {
  if (key === "mcap_usd" || key === "tvl_usd") return big(v);
  if (key === "age_h") return v < 48 ? `${v.toFixed(0)} jam` : `${(v / 24).toFixed(0)} hari`;
  if (key === "fee_ratio" || key === "wall_ratio") return `${v.toFixed(1)}×`;
  return `${key.startsWith("trend") && v > 0 ? "+" : ""}${v.toFixed(1)}%`;
}

const third = (key, t) => (t ? `<span class="${tone(t.median_pct)}">${pct(t.median_pct)}</span><div class="pool-sub">${amount(key, t.from)} sampai ${amount(key, t.to)}</div>` : "—");

/** One tile per coin: judged coins by result, then the ones still under 4 hours, then what is still needed. */
export function studyBoard(study) {
  const { coins, target, tape } = study.evaluation;
  const done = tape.map(t => `<li class="tile ${t.net_4h_pct > 0 ? "won" : "lost"}"><b>${esc(t.symbol)}</b><span>${pct(t.net_4h_pct, 1)}</span></li>`);
  const waiting = study.running.filter(c => c.net_4h_pct == null).map(c => `<li class="tile live"><b>${esc(c.symbol)}</b><span class="${tone(net(c))}">${pct(net(c), 1)}</span>
    <progress max="4" value="${Math.min(4, elapsed(c)).toFixed(2)}" aria-label="${esc(c.symbol)}, ${elapsed(c).toFixed(1)} dari 4 jam"></progress></li>`);
  const empty = Math.max(0, target - coins - waiting.length);
  return `<ul class="board" aria-label="Hasil per koin di jam ke-4">${done.join("")}${waiting.join("")}${`<li class="tile empty" aria-hidden="true"></li>`.repeat(empty)}</ul>`;
}

/** The one sentence that says where the study stands. */
export function studyHeadline(study) {
  const ev = study.evaluation;
  if (!study.enabled && !ev.coins) return "Studi belum jalan";
  if (!ev.rule) return `${ev.coins} dari ${ev.target} koin selesai`;
  return { none: "Belum ada cara yang untung", testing: "Ada calon pola, lagi diuji di koin baru", confirmed: "Polanya terbukti di koin baru", failed: "Calon polanya gagal di koin baru" }[ev.rule.status];
}

const group = s => (s.n ? `<b class="${tone(s.mean_pct)}">${pct(s.mean_pct)}</b> rata-rata, ${s.win_pct}% untung, ${s.n} koin` : "belum ada koin");

function ruleText(ev) {
  const r = ev.rule;
  if (!r) return `<p class="lede">${ev.target} koin pertama dipakai buat nyari calon pola. Setelah itu polanya dikunci dan diuji di koin baru, biar ketahuan beneran bagus atau cuma kebetulan.</p>`;
  if (r.status === "none") return `<p class="lede">Dari ${r.tried} kombinasi cara dan ciri koin, nggak ada yang untung di ${ev.target} koin pertama. Modelnya perlu diubah, bukan ditambah datanya.</p>`;
  const coin = r.feature ? `koin dengan ${esc(TRAIT[r.feature].toLowerCase())} ${r.side === "low" ? "di bawah" : "mulai dari"} ${amount(r.feature, r.limit)}` : "semua jenis koin";
  return `<p class="lede"><b>${METHOD[r.method][0]}</b> di ${coin}. Ini yang terbaik dari ${r.tried} kombinasi, jadi angka pencariannya pasti kebagusan.</p>
    <dl class="figures two-up"><div><dt>Waktu dicari</dt><dd>${group(r.found)}</dd></div><div><dt>Di koin baru, maksimal ${r.need}</dt><dd>${group(r.fresh)}</dd></div></dl>`;
}

function whyText(ev) {
  const w = ev.why;
  return `<p class="pane-text">Di model wallet, koin biasanya dapat fee <b>${pct(w.fees_pct)}</b>, tapi pergerakan harga ngasih <b class="${tone(w.price_loss_pct)}">${pct(w.price_loss_pct)}</b> dan biaya ${pct(-w.costs_pct)}.
    ${w.lost ? `Dari ${w.lost} koin yang rugi, ${w.lost_price_down} harganya turun.` : ""}</p>`;
}

// ---------------------------------------------------------------- list
const table = (cols, rows, mode) => `<div class="tablewrap"><table class="stack"><thead><tr>${heads(cols, view.sort[mode])}</tr></thead><tbody>${rows}</tbody></table></div>`;
const line = (id, cells) => `<tr data-id="${esc(id)}" class="${view.item === id ? "selected" : ""}">${cells}</tr>`;
const first = (title, note) => `<td><button type="button" class="pool-select">${esc(title)}</button><div class="pool-sub">${esc(note)}</div></td>`;

function methodTable(ev) {
  const hour = (m, h) => m.hours.find(x => x.h === h)?.median_pct;
  const cols = [["name", "Cara", "", ""], ["median_pct", "Median", "jam ke-4"], ["mean_pct", "Rata-rata", "jam ke-4"], ["win_pct", "Koin untung"], ["h1", "1 jam", "median"], ["h2", "2 jam", "median"], ["h8", "8 jam", "median"], [null, "Beda sama model", "", ""]];
  const value = (m, k) => (k === "name" ? METHOD[m.key][0] : /^h\d$/.test(k) ? hour(m, Number(k[1])) : m[k]);
  return table(cols, sorted(ev.methods, view.sort.methods, value).map(m => line(`m:${m.key}`, `${first(...METHOD[m.key])}
    <td class="r ${tone(m.median_pct)}"><strong>${pct(m.median_pct)}</strong></td><td class="r ${tone(m.mean_pct)}">${pct(m.mean_pct)}</td><td class="r">${m.win_pct}%</td>
    ${[1, 2, 8].map(h => `<td class="r ${tone(hour(m, h))}">${pct(hour(m, h), 1)}</td>`).join("")}<td>${badge(m.verdict)}</td>`)).join(""), "methods");
}

/** Judged coins from the server, plus the ones still under 4 hours, in one shape. */
function coinList() {
  const waiting = last.running.filter(c => c.net_4h_pct == null).map(c => ({
    id: c.id, symbol: c.symbol, pool: c.pool, started_at: c.started_at, waiting: true, features: c.features, hours: elapsed(c), price_4h_pct: null,
    nets: Object.fromEntries(c.lanes.map(l => [l.key, (100 * l.net_sol) / c.size_sol])), fees: Object.fromEntries(c.lanes.map(l => [l.key, (100 * l.fees_sol) / c.size_sol])) }));
  const judged = (view.coins || []).map(r => ({ ...r, id: `${r.pool}-${Math.round(r.started_at)}`, nets: Object.fromEntries(Object.entries(r.methods).map(([k, m]) => [k, m.marks[4]])) }));
  return [...waiting, ...judged];
}

function coinTable(coins) {
  if (!coins.length) return view.coins || !last.trials ? `<p class="hidden-note">Belum ada koin. Studi nyari sendiri begitu ada yang lolos filter.</p>` : `<div class="skel"></div><div class="skel"></div>`;
  const cols = [["symbol", "Koin", "", ""], ...Object.keys(METHOD).map(k => [k, METHOD[k][0], "", k === "base" ? "r" : "r cell"]), ["price_4h_pct", "Harga koin"], ["best", "Terbaik", "", "r phone"]];
  const top = r => Object.entries(r.nets).reduce((a, b) => (b[1] > a[1] ? b : a));
  const value = (r, k) => (k === "best" ? top(r)[1] : k in METHOD ? r.nets[k] : k === "started_at" ? r.started_at + (r.waiting ? 1e10 : 0) : r[k]);
  return table(cols, sorted(coins, view.sort.coins, value).map(r => {
    const [best, net] = top(r);
    return line(`c:${r.id}`, `${first(r.symbol, r.waiting ? `jam ${r.hours.toFixed(1)} dari 4` : when(r.started_at))}
      ${Object.keys(METHOD).map(k => `<td class="r ${k === "base" ? "" : "cell "}${tone(r.nets[k])}${k === best && net > 0 ? " win" : ""}">${pct(r.nets[k], 1)}</td>`).join("")}
      <td class="r">${pct(r.price_4h_pct, 1)}</td><td class="r phone ${tone(net)}">${pct(net, 1)}<div class="pool-sub">${METHOD[best][0]}</div></td>`);
  }).join(""), "coins");
}

function traitTable(ev) {
  const cols = [["name", "Ciri waktu masuk", "", ""], [null, "Terkecil", "median", ""], [null, "Tengah", "median", ""], [null, "Terbesar", "median", ""], ["p", "Kesimpulan", "", ""]];
  return `${ev.why ? whyText(ev) : ""}${table(cols, sorted(ev.patterns, view.sort.traits, (p, k) => (k === "name" ? TRAIT[p.key] : p[k])).map(p => line(`t:${p.key}`,
    `<td><button type="button" class="pool-select">${TRAIT[p.key]}</button></td>${[0, 1, 2].map(i => `<td>${third(p.key, p.thirds[i])}</td>`).join("")}<td>${badge(p.verdict)}</td>`)).join(""), "traits")}
    <p class="hidden-note">Koin dibagi tiga kelompok sama besar dari nilai terkecil. Hasilnya pakai model wallet di jam ke-4.</p>`;
}

// ---------------------------------------------------------------- detail
function coinPane(r) {
  const body = pane(`c:${r.id}`, r.symbol, r.waiting ? `Jam ${r.hours.toFixed(1)} dari 4, belum dinilai` : `Mulai ${when(r.started_at)}`,
    `<a class="ext-link" href="https://app.meteora.ag/dlmm/${esc(r.pool)}" target="_blank" rel="noopener">Meteora ↗</a>`);
  const b = r.methods?.base, facts = Object.keys(TRAIT).filter(k => r.features?.[k] != null);
  body.innerHTML = `${b ? figures([["Model wallet", pct(b.marks[4]), "jam ke-4", tone(b.marks[4])], ["Fee masuk", pct(b.fees_pct)], ["Harga koin", pct(r.price_4h_pct, 1), `terendah ${pct(r.low_4h_pct, 1)}`],
      ["Biaya", pct(-b.costs_pct)], ["Pindah bin", `${b.moves}×`], ["Data bolong", `${b.gaps}×`]], "three") : ""}
    ${r.waiting || r.tax_verified ? "" : `<p class="pane-text muted">Pajak token belum pasti dan nggak dihitung.</p>`}
    <div class="pane-sec"><h3>${r.waiting ? "Hasil sementara" : "Semua cara di jam ke-4"}</h3>${bars(Object.keys(METHOD).map(k => ({ name: METHOD[k][0], value: r.nets[k] })).sort((x, y) => y.value - x.value))}</div>
    ${r.methods ? `<div class="pane-sec"><h3>Per jam</h3><div class="tablewrap"><table class="mini"><thead><tr><th>Cara</th>${[1, 2, 4, 8].map(h => `<th class="r">${h} jam</th>`).join("")}</tr></thead><tbody>${Object.entries(r.methods).map(([k, m]) => `<tr><td>${METHOD[k][0]}</td>${[1, 2, 4, 8].map(h => `<td class="r ${tone(m.marks[h])}">${pct(m.marks[h], 1)}</td>`).join("")}</tr>`).join("")}</tbody></table></div></div>` : ""}
    <div class="pane-sec"><h3>Kondisi waktu masuk</h3><dl class="facts">${facts.map(k => `<div><dt>${TRAIT[k]}</dt><dd>${amount(k, r.features[k])}</dd></div>`).join("")}</dl></div>`;
}

function methodPane(m) {
  const judged = coinList().filter(r => !r.waiting);
  pane(`m:${m.key}`, METHOD[m.key][0], METHOD[m.key][1]).innerHTML = `${m.n ? figures([["Median", pct(m.median_pct), "jam ke-4", tone(m.median_pct)], ["Koin untung", `${m.win_pct}%`, `dari ${m.n} koin`], ["Fee masuk", pct(m.fees_pct), "median"]], "three") : ""}
    ${m.key === "base" || !m.n ? "" : `<p class="pane-text">Dibanding model wallet di koin yang sama: <b class="${tone(m.vs_base_pct)}">${pct(m.vs_base_pct)}</b> (median). ${badge(m.verdict)}</p>`}
    <div class="pane-sec"><h3>Median per jam</h3>${bars(m.hours.map(h => ({ name: `${h.h} jam`, value: h.median_pct })))}</div>
    <div class="pane-sec"><h3>Hasil per koin</h3>${bars(judged.map(r => ({ name: r.symbol, value: r.nets[m.key] })).sort((x, y) => y.value - x.value).slice(0, 60))}</div>`;
}

/** One dot per coin, ordered by the trait. Rank, not value, so one huge pool does not squash the rest. */
function traitPane(p) {
  const rows = coinList().filter(r => !r.waiting && r.features[p.key] != null).sort((a, b) => a.features[p.key] - b.features[p.key]);
  const top = Math.max(...rows.map(r => Math.abs(r.nets.base)), 1), X = i => 10 + (i / Math.max(1, rows.length - 1)) * 380, Y = v => 90 - (v / top) * 80;
  pane(`t:${p.key}`, TRAIT[p.key], p.rho == null ? "Butuh minimal 20 koin" : `Korelasi ${p.rho >= 0 ? "+" : ""}${p.rho.toFixed(2)}`).innerHTML = `
    <p class="pane-text">${p.verdict === "clear" || p.verdict === "leaning" ? `Makin ${p.rho > 0 ? "besar" : "kecil"} nilainya, hasilnya ${p.verdict === "clear" ? "" : "cenderung "}makin bagus.` : p.verdict === "too few coins" ? "Datanya belum cukup buat bilang ngaruh atau nggak." : "Belum kelihatan ngaruh ke hasil."} ${badge(p.verdict)}</p>
    ${rows.length > 2 ? `<div class="pane-sec"><h3>Tiap titik satu koin</h3><svg class="scatter" viewBox="0 0 400 180" role="img" aria-label="Hasil per koin menurut ${esc(TRAIT[p.key].toLowerCase())}"><line x1="0" x2="400" y1="90" y2="90" />${rows.map((r, i) => `<circle class="${r.nets.base > 0 ? "up" : "down"}" cx="${X(i).toFixed(1)}" cy="${Y(r.nets.base).toFixed(1)}" r="4"><title>${esc(r.symbol)} ${pct(r.nets.base)}, ${amount(p.key, r.features[p.key])}</title></circle>`).join("")}</svg>
      <div class="axis"><span>${amount(p.key, rows[0].features[p.key])}</span><span>atas untung, bawah rugi</span><span>${amount(p.key, rows[rows.length - 1].features[p.key])}</span></div></div>` : ""}
    <div class="pane-sec"><h3>Paling bagus</h3>${bars([...rows].sort((a, b) => b.nets.base - a.nets.base).slice(0, 8).map(r => ({ name: `${r.symbol} · ${amount(p.key, r.features[p.key])}`, value: r.nets.base })))}</div>`;
}

async function loadCoins() {
  if (view.asked === last.trials) return;
  view.asked = last.trials;
  try {
    view.coins = (await api("/api/study/coins")).coins;
  } catch { view.asked = -1; return; }  // The next refresh tries again.
  renderStudy();
}

function strip(ev) {
  const best = [...ev.methods].filter(m => m.n).sort((a, b) => b.median_pct - a.median_pct)[0], waiting = last.running.filter(c => c.net_4h_pct == null).length;
  return figures([
    ["Koin dinilai", ev.coins, `${waiting} lagi dites, target ${ev.target}`], ["Cara terbaik sejauh ini", best ? METHOD[best.key][0] : "—", best ? `median ${pct(best.median_pct)}` : "nunggu jam ke-4", "words"],
    ["Untung pakai cara itu", best ? `${best.win_pct}%` : "—", best ? `dari ${best.n} koin` : ""], ["Model wallet", pct(ev.overall.median_pct), "median, jam ke-4", tone(ev.overall.median_pct)],
  ]);
}

export function renderStudy(data, item) {
  if (data) last = data;
  if (item !== undefined) { view.item = item; if (item) view.mode = { m: "methods", c: "coins", t: "traits" }[item[0]] || view.mode; }
  if (!last || $("#view-study").hidden) return;
  const ev = last.evaluation, button = $("#studyToggle"), coins = coinList();
  const focus = document.activeElement?.closest?.("#studyRoot button");
  const again = focus && (focus.dataset.sort ? `[data-sort="${focus.dataset.sort}"]` : focus.dataset.v ? `[data-v="${focus.dataset.v}"]` : focus.closest("tr") ? `tr[data-id="${focus.closest("tr").dataset.id}"] button` : null);
  button.textContent = last.enabled ? "Stop studi" : "Mulai studi";
  button.classList.toggle("btn-primary", !last.enabled);
  $("#studyNote").textContent = last.enabled ? "Jalan siang malam" : "Mati";
  const found = { m: k => ev.methods.find(m => m.key === k), c: k => coins.find(c => c.id === k), t: k => ev.patterns.find(p => p.key === k) };
  let picked = view.item && found[view.item[0]]?.(view.item.slice(2));
  if (!picked && !(view.item?.[0] === "c" && !view.coins)) {
    const lead = { methods: ["m", [...ev.methods].sort((a, b) => (b.median_pct ?? 0) - (a.median_pct ?? 0))[0]?.key], coins: ["c", coins[0]?.id], traits: ["t", ev.patterns[0]?.key] }[view.mode];
    view.item = lead[1] ? lead.join(":") : null;
    picked = view.item && found[lead[0]](lead[1]);
  }
  const extra = [last.archived ? `${last.archived} hasil lama disimpan terpisah karena fee-nya dulu belum kebaca penuh.` : "", last.discarded ? `${last.discarded} tes yang keputus dibuang.` : "", esc(last.note)].filter(Boolean).join(" ");
  $("#studyRoot").innerHTML = `
    ${last.error ? `<div class="refusal" role="alert"><b>Studi nggak bisa jalan</b>${esc(last.error)}</div>` : ""}
    ${last.enabled && last.feed_error ? `<div class="refusal"><b>Data lagi bermasalah</b>${esc(last.feed_error)}</div>` : ""}
    ${strip(ev)}
    <div class="rule"><h2>${studyHeadline(last)}</h2>${ruleText(ev)}${extra ? `<p class="muted">${extra}</p>` : ""}</div>
    <div class="bar filters">${segment("mode", [["methods", "Per cara"], ["coins", "Per koin"], ["traits", "Ciri koin"]], view.mode, "Lihat")}<span class="muted">${last.size_sol} SOL per cara, tujuh cara di koin yang sama</span></div>
    ${view.mode === "coins" ? coinTable(coins) : !ev.coins ? `<p class="hidden-note">Hasil pertama keluar setelah ada koin yang jalan 4 jam.</p>` : view.mode === "methods" ? methodTable(ev) : traitTable(ev)}`;
  if (!picked || !ev.coins && view.item[0] !== "c") pane("study-empty", "Model Study", "Detailnya muncul di sini begitu ada hasil.").innerHTML = "";
  else ({ m: methodPane, c: coinPane, t: traitPane })[view.item[0]](picked);
  if (again) $("#studyRoot").querySelector(again)?.focus({ preventScroll: true });
  loadCoins();
}

export async function toggleStudy() {
  try {
    const enabled = !last?.enabled;
    if (!enabled && last.running.length && !window.confirm(`Stop studi? ${last.running.length} koin yang lagi dites bakal ditutup. Yang belum 4 jam dibuang.`)) return;
    await api("/api/study", { method: "POST", body: JSON.stringify({ enabled }) });
    notify(enabled ? "Studi mulai jalan di paper" : "Studi berhenti. Hasil koin yang selesai tetap disimpan.");
    await refresh();
  } catch (err) {
    notify(err.message);
  }
}

export async function copyStudy() {
  try {
    const { report } = await api("/api/study/report");
    $("#studyReport").hidden = false;
    await copyText(report, $("#studyReport"));
  } catch (err) {
    notify(err.message);
  }
}

export function initStudy(tools) {
  ({ api, notify, refresh, open } = tools);
  $("#studyRoot").addEventListener("click", e => {
    const sort = e.target.closest("[data-sort]")?.dataset.sort, mode = e.target.closest("[data-v]")?.dataset.v, row = e.target.closest("tr[data-id]");
    if (sort) { view.sort[view.mode] = nextSort(view.sort[view.mode], sort); renderStudy(); }
    else if (mode) { view.mode = mode; view.item = null; renderStudy(); }
    else if (row) open("study", row.dataset.id);
  });
  $("#studyToggle").addEventListener("click", toggleStudy);
  $("#studyCopy").addEventListener("click", copyStudy);
}

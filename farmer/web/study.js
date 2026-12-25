// Model Study: one fixed strategy on many coins, and which kinds of coin suit it.
import { esc } from "./depth.js?v=3";
import { copyText } from "./backlog.js?v=3";

const $ = sel => document.querySelector(sel);
let api, notify, refresh, last;

export const pct = (v, digits = 2) => (Number.isFinite(v) ? `${v >= 0 ? "+" : ""}${v.toFixed(digits)}%` : "—");
const tone = v => (v > 0 ? "pos" : v < 0 ? "neg" : "");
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
const table = (head, rows) => `<div class="tablewrap"><table class="stack"><thead><tr>${head}</tr></thead><tbody>${rows}</tbody></table></div>`;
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

function traits(f) {
  if (!f) return "";
  return [`1 jam ${amount("trend_1h_pct", f.trend_1h_pct)}`, `gerak ${f.swing_5m_pct.toFixed(1)}%/5m`, f.age_h == null ? "" : `umur ${amount("age_h", f.age_h)}`,
    f.mcap_usd ? `MC ${big(f.mcap_usd)}` : ""].filter(Boolean).join(" · ");
}

const third = (key, t) => (t ? `<span class="${tone(t.median_pct)}">${pct(t.median_pct)}</span><div class="pool-sub">${amount(key, t.from)} sampai ${amount(key, t.to)}</div>` : "—");

const coinRow = r => {
  const b = r.methods.base;
  const [best, top] = Object.entries(r.methods).map(([k, m]) => [k, m.marks[4]]).reduce((x, y) => (y[1] > x[1] ? y : x));
  return `<tr><td><strong>${esc(r.symbol)}</strong>${r.tax_verified ? "" : `<div class="pool-sub">pajak token belum pasti</div>`}</td>
  <td class="r ${tone(b.marks[4])}"><strong>${pct(b.marks[4])}</strong></td><td class="r">${pct(b.fees_pct)}</td><td class="r">${pct(r.price_4h_pct, 1)}</td>
  <td>${METHOD[best][0]}<div class="pool-sub ${tone(top)}">${pct(top)}</div></td><td class="wrap">${traits(r.features)}</td></tr>`;
};

function runningRow(c) {
  const best = c.lanes.reduce((x, y) => (y.net_sol > x.net_sol ? y : x));
  return `<tr><td><strong>${esc(c.symbol)}</strong></td><td class="r ${tone(net(c))}"><strong>${pct(net(c))}</strong></td>
  <td class="r">${pct((100 * c.lanes[0].fees_sol) / c.size_sol)}</td><td class="r">${elapsed(c).toFixed(1)} jam<div class="pool-sub">${c.net_4h_pct == null ? "dinilai di jam ke-4" : "sudah dinilai, lanjut ke jam ke-8"}</div></td>
  <td>${METHOD[best.key][0]}<div class="pool-sub ${tone(best.net_sol)}">${pct((100 * best.net_sol) / c.size_sol)}</div></td><td class="wrap">${traits(c.features)}</td></tr>`;
}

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
  return `<p class="lede">Di model wallet, koin biasanya dapat fee <b>${pct(w.fees_pct)}</b>, tapi pergerakan harga ngasih <b class="${tone(w.price_loss_pct)}">${pct(w.price_loss_pct)}</b> dan biaya ${pct(-w.costs_pct)}.
    ${w.lost ? `Dari ${w.lost} koin yang rugi, ${w.lost_price_down} harganya turun.` : ""}</p>`;
}

const methodRow = m => `<tr><td><strong>${METHOD[m.key][0]}</strong><div class="pool-sub">${METHOD[m.key][1]}</div></td>
  <td class="r ${tone(m.mean_pct)}"><strong>${pct(m.mean_pct)}</strong></td><td class="r ${tone(m.median_pct)}">${pct(m.median_pct)}</td><td class="r">${m.win_pct}%</td>
  ${m.hours.map(h => `<td class="r ${tone(h.median_pct)}">${pct(h.median_pct, 1)}</td>`).join("")}<td>${badge(m.verdict)}</td></tr>`;

export function renderStudy(data) {
  if (data) last = data;
  if (!last || $("#view-study").hidden) return;
  const ev = last.evaluation;
  const button = $("#studyToggle");
  button.textContent = last.enabled ? "Stop studi" : "Mulai studi";
  button.classList.toggle("btn-primary", !last.enabled);
  $("#studyNote").textContent = last.enabled ? "Jalan siang malam" : "Mati";
  const coins = "<th>Koin</th><th class=\"r\">Hasil jam ke-4</th><th class=\"r\">Fee</th><th class=\"r\">Harga koin</th><th>Cara terbaik</th><th>Kondisi waktu masuk</th>";
  $("#studyRoot").innerHTML = `
    ${last.error ? `<div class="refusal" role="alert"><b>Studi nggak bisa jalan</b>${esc(last.error)}</div>` : ""}
    ${last.enabled && last.feed_error ? `<div class="refusal"><b>Data lagi bermasalah</b>${esc(last.feed_error)}</div>` : ""}
    <h2 class="headline">${studyHeadline(last)}</h2>
    <p class="lede">Tujuh cara dites bareng di koin yang sama, sampai ${last.max_coins} koin sekaligus. Kotak di bawah pakai model wallet: ${last.size_sol} SOL, 1 bin di bawah harga.
      ${last.archived ? ` ${last.archived} hasil lama disimpan terpisah karena fee-nya belum kebaca penuh.` : ""}${last.discarded ? ` ${last.discarded} tes yang keputus dibuang.` : ""} ${esc(last.note)}</p>
    ${studyBoard(last)}
    <h2>Calon pola</h2>${ruleText(ev)}
    ${ev.coins ? `<h2>Cara mana yang paling bagus</h2>
      ${table(`<th>Cara</th><th class="r">Rata-rata<small>jam ke-4</small></th><th class="r">Median<small>jam ke-4</small></th><th class="r">Koin untung</th>${[1, 2, 4, 8].map(h => `<th class="r">${h} jam<small>median</small></th>`).join("")}<th>Beda sama model wallet</th>`, ev.methods.map(methodRow).join(""))}
      <h2>Kenapa untung atau rugi</h2>${whyText(ev)}
      <h2>Ciri koin yang ngaruh</h2>
      <p class="muted">Koin dibagi tiga kelompok sama besar dari nilai terkecil. Angkanya median hasil model wallet di jam ke-4.</p>
      ${table("<th>Ciri waktu masuk</th><th>Terkecil</th><th>Tengah</th><th>Terbesar</th><th>Kesimpulan</th>", ev.patterns.map(p => `<tr><td><strong>${TRAIT[p.key]}</strong></td>${[0, 1, 2].map(i => `<td>${third(p.key, p.thirds[i])}</td>`).join("")}<td>${badge(p.verdict)}</td></tr>`).join(""))}` : ""}
    ${last.running.length ? `<h2>Lagi dites</h2>${table("<th>Koin</th><th class=\"r\">Sekarang</th><th class=\"r\">Fee</th><th class=\"r\">Lama</th><th>Cara terbaik</th><th>Kondisi waktu masuk</th>", last.running.map(runningRow).join(""))}` : ""}
    ${ev.suits.length ? `<h2>Koin yang cocok</h2>${table(coins, ev.suits.slice(0, 5).map(coinRow).join(""))}` : ""}
    ${ev.avoid.length ? `<h2>Koin yang nggak cocok</h2>${table(coins, ev.avoid.slice(0, 5).map(coinRow).join(""))}` : ""}`;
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
  ({ api, notify, refresh } = tools);
  $("#studyToggle").addEventListener("click", toggleStudy);
  $("#studyCopy").addEventListener("click", copyStudy);
}

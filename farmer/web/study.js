// Model Study: one fixed strategy on many coins, and which kinds of coin suit it.
import { esc } from "./depth.js?v=3";
import { copyText } from "./backlog.js?v=3";

const $ = sel => document.querySelector(sel);
let api, notify, refresh, last;

export const pct = (v, digits = 2) => (Number.isFinite(v) ? `${v >= 0 ? "+" : ""}${v.toFixed(digits)}%` : "—");
const tone = v => (v > 0 ? "pos" : v < 0 ? "neg" : "");
const VERDICT = { clear: ["badge-OPEN", "Jelas"], leaning: ["badge-CAREFUL", "Condong"], "no difference": ["badge-SKIP", "Nggak ngaruh"], "too few coins": ["badge-SKIP", "Data kurang"] };
const TRAIT = {
  "Calm coin (small swings, flat last hour)": "Koin tenang atau nggak", "Average 5-minute swing": "Rata-rata gerak per 5 menit",
  "Price move over 1h, up or down": "Gerak harga 1 jam terakhir", "Pool age": "Umur pool", "Market cap": "Market cap", "Pool TVL": "TVL pool",
  "1h volume / TVL": "Volume 1 jam ÷ TVL", "Fee / bin step": "Fee ÷ bin step",
};
const sideName = l => ({ calm: "Tenang", other: "Nggak tenang" })[l] || l.replace(/^under /, "Di bawah ").replace(/ or more$/, " ke atas");
const table = (head, rows) => `<div class="tablewrap"><table class="stack"><thead><tr>${head}</tr></thead><tbody>${rows}</tbody></table></div>`;
const elapsed = c => (Date.now() / 1000 - c.started_at) / 3600;
const net = c => (100 * c.lanes[0].net_sol) / c.size_sol;

function traits(f) {
  if (!f) return "";
  return [`gerak ${f.swing_5m_pct.toFixed(1)}%/5m`, `1 jam ${f.move_1h_pct.toFixed(1)}%`, f.age_h == null ? "" : `umur ${f.age_h < 48 ? `${f.age_h.toFixed(0)} jam` : `${(f.age_h / 24).toFixed(0)} hari`}`,
    f.mcap_usd ? `MC $${f.mcap_usd >= 1e6 ? `${(f.mcap_usd / 1e6).toFixed(1)}M` : `${Math.round(f.mcap_usd / 1e3)}K`}` : ""].filter(Boolean).join(" · ");
}

function side(s) {
  return s.n ? `${esc(sideName(s.label))}<div class="pool-sub"><span class="${tone(s.median_pct)}">${pct(s.median_pct)}</span> median · ${s.win_pct}% untung · ${s.n} koin</div>`
    : `${esc(sideName(s.label))}<div class="pool-sub">belum ada koin</div>`;
}

const coinRow = r => `<tr><td><strong>${esc(r.symbol)}</strong>${r.tax_verified ? "" : `<div class="pool-sub">pajak token belum pasti</div>`}</td>
  <td class="r ${tone(r.net_4h_pct)}"><strong>${pct(r.net_4h_pct)}</strong></td><td class="r">${pct(r.net_pct)}<div class="pool-sub">${r.hours.toFixed(1)} jam</div></td>
  <td class="r">${r.rebalances}×</td><td class="wrap">${traits(r.features)}</td></tr>`;

const runningRow = c => `<tr><td><strong>${esc(c.symbol)}</strong><div class="pool-sub">${c.calm ? "tenang" : "nggak tenang"}</div></td>
  <td class="r ${tone(net(c))}"><strong>${pct(net(c))}</strong></td>
  <td class="r">${elapsed(c).toFixed(1)} jam<div class="pool-sub">${c.net_4h_pct == null ? "dinilai di jam ke-4" : "untung, lanjut sampai 24 jam"}</div></td>
  <td class="r">${c.lanes[0].rebalances}×</td><td class="wrap">${traits(c.features)}</td></tr>`;

/** One tile per coin: finished coins by result, then the ones running, then what is still needed. */
export function studyBoard(study) {
  const { coins, target } = study.evaluation;
  const done = study.tape.map(t => `<li class="tile ${t.net_4h_pct > 0 ? "won" : "lost"}"><b>${esc(t.symbol)}</b><span>${pct(t.net_4h_pct, 1)}</span></li>`);
  const waiting = study.running.filter(c => c.net_4h_pct == null).map(c => `<li class="tile live"><b>${esc(c.symbol)}</b><span class="${tone(net(c))}">${pct(net(c), 1)}</span>
    <progress max="4" value="${Math.min(4, elapsed(c)).toFixed(2)}" aria-label="${esc(c.symbol)}, ${elapsed(c).toFixed(1)} dari 4 jam"></progress></li>`);
  const empty = Math.max(0, target - coins - waiting.length);
  return `<ul class="board" aria-label="Hasil per koin di jam ke-4">${done.join("")}${waiting.join("")}${`<li class="tile empty" aria-hidden="true"></li>`.repeat(empty)}</ul>`;
}

/** The one sentence that says where the study stands. */
export function studyHeadline(study) {
  const ev = study.evaluation, calm = ev.patterns[0];
  if (!study.enabled && !ev.coins) return "Studi belum jalan";
  if (ev.coins < ev.target) return `${ev.coins} dari ${ev.target} koin selesai`;
  if (calm.verdict === "too few coins") return `${ev.coins} koin selesai, tapi salah satu kelompok masih kurang`;
  if (calm.verdict === "no difference") return "Koin tenang ternyata nggak lebih bagus";
  return calm.high.median_pct > calm.low.median_pct ? "Koin tenang lebih cocok buat model ini" : "Koin tenang malah lebih jelek";
}

export function renderStudy(data) {
  if (data) last = data;
  if (!last || $("#view-study").hidden) return;
  const ev = last.evaluation;
  const button = $("#studyToggle");
  button.textContent = last.enabled ? "Stop studi" : "Mulai studi";
  button.classList.toggle("btn-primary", !last.enabled);
  $("#studyNote").textContent = last.enabled ? "Jalan siang malam" : "Mati";
  const coins = "<th>Koin</th><th class=\"r\">Hasil jam ke-4</th><th class=\"r\">Hasil akhir</th><th class=\"r\">Pindah bin</th><th>Kondisi waktu masuk</th>";
  $("#studyRoot").innerHTML = `
    ${last.error ? `<div class="refusal" role="alert"><b>Studi nggak bisa jalan</b>${esc(last.error)}</div>` : ""}
    ${last.enabled && last.feed_error ? `<div class="refusal"><b>Data lagi bermasalah</b>${esc(last.feed_error)}</div>` : ""}
    <h2 class="headline">${studyHeadline(last)}</h2>
    <p class="lede">Meniru dua wallet itu: ${last.size_sol} SOL, 1 bin di bawah harga, ikut harga tanpa swap. Koin dipilih otomatis, tiga sekaligus.${ev.coins && ev.coins < ev.target ? " Masih terlalu awal buat disimpulkan." : ""}
      ${last.discarded ? ` ${last.discarded} tes yang keputus dibuang.` : ""} ${esc(last.note)}</p>
    ${studyBoard(last)}
    ${last.running.length ? `<h2>Lagi dites</h2>${table("<th>Koin</th><th class=\"r\">Sekarang</th><th class=\"r\">Lama</th><th class=\"r\">Pindah bin</th><th>Kondisi waktu masuk</th>", last.running.map(runningRow).join(""))}` : ""}
    ${ev.coins ? `<h2>Ciri yang membedakan</h2>
      <p class="muted">Semua koin di jam ke-4: median ${pct(ev.overall.median_pct)}, rata-rata ${pct(ev.overall.mean_pct)}${ev.mean_without_best3_pct == null ? "" : `, atau ${pct(ev.mean_without_best3_pct)} tanpa tiga koin terbaik`}. ${ev.overall.win_pct}% untung.</p>
      ${table("<th>Ciri waktu masuk</th><th>Kelompok 1</th><th>Kelompok 2</th><th>Kesimpulan</th>", ev.patterns.map(p => `<tr><td><strong>${esc(TRAIT[p.name] || p.name)}</strong></td><td>${side(p.low)}</td><td>${side(p.high)}</td>
        <td><span class="badge ${VERDICT[p.verdict][0]}">${VERDICT[p.verdict][1]}</span></td></tr>`).join(""))}` : ""}
    ${ev.suits.length ? `<h2>Koin yang cocok</h2>${table(coins, ev.suits.map(coinRow).join(""))}` : ""}
    ${ev.avoid.length ? `<h2>Koin yang nggak cocok</h2>${table(coins, ev.avoid.map(coinRow).join(""))}` : ""}`;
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

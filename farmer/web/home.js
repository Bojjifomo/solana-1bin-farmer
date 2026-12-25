// Beranda: what is happening now, the one next step, and the shortest way to act on it.
import { esc } from "./depth.js?v=3";
import { say } from "./words.js?v=1";
import { pct, studyBoard, studyHeadline } from "./study.js?v=3";

const $ = sel => document.querySelector(sel);
const sol = v => `${v >= 0 ? "+" : ""}${v.toFixed(3)}`;
const tone = v => (v > 0 ? "pos" : v < 0 ? "neg" : "");
const clock = ts => new Date(ts * 1000).toLocaleTimeString("id-ID", { hour: "2-digit", minute: "2-digit" });

/** Exactly one recommendation, most urgent first. */
export function nextStep({ status, study, backlog }) {
  if (status.offline) return { title: "Lagi offline", text: "Koin di sini cuma contoh. Data asli muncul kalau server jalan online." };
  if (status.source !== "live-meteora") return { title: "Data pasar nggak kebaca", text: "Koin di sini cuma contoh. Coba scan ulang di Cari koin.", label: "Buka Cari koin", action: "radar" };
  if (backlog?.issues.some(i => i.level === "error")) return { title: "Ada error hari ini", text: "Cek Backlog, lalu copy laporannya buat Claude.", label: "Buka Backlog", action: "backlog" };
  if (!study || study.error) return { title: "Studi nggak bisa jalan", text: study?.error || "Server belum kenal fitur ini.", label: "Buka Backlog", action: "backlog" };
  const ev = study.evaluation;
  if (ev.rule && ev.rule.status !== "testing") return { title: "Hasil studinya keluar", text: "Copy laporannya dan kirim ke Claude buat dievaluasi.", label: "Copy laporan", action: "copy-study" };
  if (!study.enabled) return { title: "Mulai Model Study", text: "Bot milih koin sendiri dan ngetes tujuh cara di paper. Uang asli nggak kepakai.", label: "Mulai studi", action: "toggle-study" };
  const waiting = study.running.filter(c => c.net_4h_pct == null).map(c => c.started_at + 4 * 3600);
  return { title: "Biarkan jalan", text: waiting.length ? `Koin berikutnya selesai sekitar jam ${clock(Math.min(...waiting))}. Pastikan Mac nggak sleep.` : "Lagi nyari koin buat dites. Pastikan Mac nggak sleep." };
}

function candidates(pools) {
  const rows = pools.filter(p => p.asym_pass).slice(0, 4);
  if (!rows.length) return `<p class="muted">Belum ada koin yang lolos filter dari ${pools.length} pool. Nggak apa-apa nunggu.</p>`;
  return `<ul class="rows">${rows.map(p => `<li>
    <button type="button" class="row-main" data-act="pool" data-pool="${esc(p.pool)}"><strong>${esc(p.symbol)}</strong>
      <span class="badge badge-${esc(p.verdict)}">${esc(p.verdict)}</span><span class="muted">${esc(say(p.verdict_summary))}</span></button>
    <button type="button" class="btn btn-go" data-act="start" data-pool="${esc(p.pool)}">Coba 0.5 SOL</button></li>`).join("")}</ul>`;
}

function positions(tasks) {
  if (!tasks.length) return `<p class="muted">Belum ada posisi terbuka.</p>`;
  return `<ul class="rows">${tasks.slice(0, 5).map(t => `<li><button type="button" class="row-main" data-act="farmer"><strong>${esc(t.symbol)}</strong>
    <span class="badge ${t.dry_run ? "badge-info" : "badge-danger"}">${t.dry_run ? "PAPER" : "LIVE"}</span>
    <span class="muted">${t.rebalance_count}× pindah bin</span></button><strong class="mono ${tone(t.pnl_sol)}">${sol(t.pnl_sol)} SOL</strong></li>`).join("")}</ul>`;
}

export function renderHome(data, act) {
  const root = $("#homeRoot");
  if ($("#view-home").hidden || !data.status) return;
  const { study, pools, journal } = data;
  const open = data.tasks.filter(t => t.status !== "CLOSED");
  const closed = journal?.summary?.paper || {};
  const step = nextStep(data);
  const focused = root.contains(document.activeElement) ? document.activeElement.dataset : null;
  const ev = study?.evaluation;
  root.innerHTML = `
    <section class="next"><div><h1>${esc(step.title)}</h1><p>${esc(step.text)}</p></div>
      ${step.label ? `<button type="button" class="btn btn-primary" data-act="${step.action}">${step.label}</button>` : ""}</section>
    ${ev ? `<section><div class="sec-head"><h2>Model Study: ${studyHeadline(study)}</h2><button type="button" class="link" data-act="study">Lihat detail</button></div>
      ${ev.coins ? `<p class="lede">${ev.overall.win_pct}% koin untung di jam ke-4, median <b class="${tone(ev.overall.median_pct)}">${pct(ev.overall.median_pct)}</b>. ${["confirmed", "failed"].includes(ev.rule?.status) ? "" : "Belum bisa disimpulkan."}</p>` : ""}
      ${studyBoard(study)}</section>` : ""}
    <div class="two">
      <section><div class="sec-head"><h2>Koin yang lolos filter</h2><button type="button" class="link" data-act="radar">Semua koin</button></div>${candidates(pools)}</section>
      <section><div class="sec-head"><h2>Posisi terbuka</h2><button type="button" class="link" data-act="farmer">Kelola</button></div>${positions(open)}
        <p class="muted">${closed.total_tasks ? `Paper yang sudah ditutup: ${closed.total_tasks} posisi, <b class="mono ${tone(closed.total_pnl_sol)}">${sol(closed.total_pnl_sol)} SOL</b>, ${closed.win_rate_pct.toFixed(0)}% untung.` : ""}</p></section>
    </div>`;
  for (const b of root.querySelectorAll("[data-act]")) b.addEventListener("click", () => act(b.dataset.act, b.dataset.pool));
  if (focused?.act) root.querySelector(`[data-act="${focused.act}"]${focused.pool ? `[data-pool="${focused.pool}"]` : ""}`)?.focus();
}

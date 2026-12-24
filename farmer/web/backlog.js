// Backlog view: today's notes, errors, slow steps and activity, plus the live rehearsal and the report.
import { esc } from "./depth.js?v=3";

const $ = sel => document.querySelector(sel);
let api, notify, refresh, currentView, last;
let queued = [];

const clock = ts => new Date(ts * 1000).toLocaleTimeString([], { hour12: false });
const secs = ms => (ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${ms}ms`);
const STATUS = { ok: ["badge-OPEN", "OK"], warn: ["badge-CAREFUL", "CEK"], fail: ["badge-WAIT", "GAGAL"], skip: ["badge-SKIP", "DILEWATI"] };

/** Browser errors wait here until the server answers, so an outage is still written down. */
export function reportClient(msg, detail = "") {
  queued = [...queued, { msg: String(msg).slice(0, 500), detail: String(detail).slice(0, 500) }].slice(-20);
}

async function sendQueued() {
  if (!queued.length) return;
  const items = queued;
  queued = [];
  try {
    await fetch("/api/backlog/client", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ items }) });
  } catch {
    queued = [...items, ...queued].slice(-20);
  }
}

export async function loadBacklog() {
  let missing = false;
  const data = await api("/api/backlog").catch(err => {
    missing = err.message === "Not found";
    return null;
  });
  // New page files with an old server process: the server has never heard of this endpoint.
  $("#staleBar").hidden = !(missing || data?.stale_code);
  if (data) sendQueued();
  return data;
}

function table(head, rows) {
  return `<div class="tablewrap"><table class="stack"><thead><tr>${head}</tr></thead><tbody>${rows}</tbody></table></div>`;
}

export function renderBacklog(data, pools) {
  if (data) last = data;
  if (pools) hydratePools(pools);
  if (!last) return;
  $("#backlogCount").textContent = String(last.issues.length);
  if ($("#view-backlog").hidden) return;
  const { notes, issues, findings, steps, actions, rehearsal } = last;
  $("#backlogRoot").innerHTML = `
    <div class="arena-section"><div class="arena-title"><h2>Yang perlu dibenerin</h2></div>
      ${findings.length ? `<ul class="backlog-list">${findings.map(f => `<li>${esc(f)}</li>`).join("")}</ul>` : `<p class="muted">Nggak ada yang lambat atau gagal hari ini.</p>`}
      ${notes.length ? `<h3>Catatan lu</h3><ul class="backlog-list">${notes.map(n => `<li><span class="mono muted">${clock(n.ts)}</span> ${esc(n.text)}</li>`).join("")}</ul>` : ""}</div>
    ${rehearsal ? `<div class="arena-section"><div class="arena-title"><h2>Gladi live · ${esc(rehearsal.symbol)}</h2>
      <span class="muted mono">${clock(rehearsal.ts)} · ${rehearsal.size_sol} SOL · nggak ada yang ditandatangani atau dikirim</span></div>
      ${table("<th>Langkah</th><th>Hasil</th><th class=\"r\">Waktu</th><th>Detail</th>", rehearsal.steps.map(s => `<tr><td>${esc(s.name)}</td>
        <td><span class="badge ${STATUS[s.status][0]}">${STATUS[s.status][1]}</span></td><td class="r">${secs(s.ms)}</td><td class="wrap">${esc(s.detail)}</td></tr>`).join(""))}</div>` : ""}
    <div class="arena-section"><div class="arena-title"><h2>Error</h2><span class="muted">${issues.length} jenis hari ini</span></div>
      ${issues.length ? table("<th>Terakhir</th><th>Di mana</th><th class=\"r\">Berapa kali</th><th>Error</th>", issues.map(i => `<tr><td class="mono">${clock(i.last)}</td>
        <td><span class="badge ${i.level === "error" ? "badge-WAIT" : "badge-CAREFUL"}">${i.level === "error" ? "ERROR" : "DITOLAK"}</span><div class="pool-sub">${esc(i.area)}</div></td>
        <td class="r">${i.count}</td><td class="wrap">${esc(i.msg)}<div class="pool-sub">${esc(i.detail)}</div></td></tr>`).join("")) : `<p class="muted">Nggak ada error hari ini.</p>`}</div>
    <div class="arena-section"><div class="arena-title"><h2>Kecepatan</h2><span class="muted">paling lambat dulu</span></div>
      ${table("<th>Langkah</th><th class=\"r\">Jalan</th><th class=\"r\">Gagal</th><th class=\"r\">Biasanya</th><th class=\"r\">Pas lambat</th><th class=\"r\">Paling lama</th>",
    [...steps].sort((a, b) => b.p95_ms - a.p95_ms).slice(0, 15).map(s => `<tr><td class="mono">${esc(s.name)}</td><td class="r">${s.n}</td>
        <td class="r ${s.failed ? "neg" : ""}">${s.failed}</td><td class="r">${secs(s.p50_ms)}</td><td class="r">${secs(s.p95_ms)}</td><td class="r">${secs(s.max_ms)}</td></tr>`).join(""))}</div>
    <div class="arena-section"><div class="arena-title"><h2>Aktivitas</h2></div>
      <ul class="backlog-list">${actions.slice(0, 60).map(a => `<li><span class="mono muted">${clock(a.ts)}</span> <strong>${esc(a.area)}</strong> ${esc(a.msg)}</li>`).join("") || "<li>Belum ada hari ini.</li>"}</ul></div>`;
}

function hydratePools(pools) {
  const select = $("#rehearsePool");
  if (document.activeElement === select) return;
  const keep = select.value;
  select.innerHTML = pools.map(p => `<option value="${esc(p.pool)}">${esc(p.symbol)} · ${p.bin_step_bps}b · ${p.base_fee_pct}%</option>`).join("");
  if (pools.some(p => p.pool === keep)) select.value = keep;
}

async function copyReport() {
  try {
    const { report } = await api("/api/backlog/report");
    $("#reportBox").hidden = false;
    await copyText(report, $("#reportText"));
  } catch (err) {
    notify(err.message);
  }
}

/** Copy `report`, and leave it selected in `box` when the browser refuses. */
export async function copyText(report, box) {
  box.value = report;
  // The Clipboard API is missing on plain http, which is how a phone reaches this over Tailscale.
  let copied = false;
  if (navigator.clipboard && window.isSecureContext) {
    copied = await navigator.clipboard.writeText(report).then(() => true, () => false);
  }
  if (!copied) {
    box.focus();
    box.setSelectionRange(0, report.length);
    copied = document.execCommand("copy");
  }
  notify(copied ? "Laporan ke-copy. Paste ke chat Claude." : "Blok teks di bawah lalu copy.");
}

export function initBacklog(tools) {
  ({ api, notify, refresh, currentView } = tools);
  window.addEventListener("error", e => reportClient(e.message, `${(e.filename || "").split("/").pop()}:${e.lineno} view ${currentView()}`));
  window.addEventListener("unhandledrejection", e => reportClient(e.reason?.message || e.reason, `${String(e.reason?.stack || "").split("\n")[1] || ""} view ${currentView()}`));
  $("#noteForm").addEventListener("submit", async e => {
    e.preventDefault();
    try {
      await api("/api/backlog/note", { method: "POST", body: JSON.stringify({ text: $("#noteText").value, view: tools.previousView() }) });
      $("#noteText").value = "";
      notify("Saved to today's backlog");
      await refresh();
    } catch (err) {
      notify(err.message);
    }
  });
  $("#copyReport").addEventListener("click", copyReport);
  $("#rehearseForm").addEventListener("submit", async e => {
    e.preventDefault();
    const button = $("#rehearseBtn");
    button.disabled = true;
    button.textContent = "Lagi gladi…";
    try {
      await api("/api/backlog/rehearse", {
        method: "POST",
        body: JSON.stringify({ pool: $("#rehearsePool").value, size_sol: Number($("#rehearseSize").value), owner: $("#rehearseOwner").value }),
      });
      notify("Gladi selesai. Nggak ada yang ditandatangani atau dikirim.");
    } catch (err) {
      notify(err.message);
    } finally {
      button.disabled = false;
      button.textContent = "Rehearse live open";
      await refresh();
    }
  });
}

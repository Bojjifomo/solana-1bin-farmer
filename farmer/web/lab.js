// Coin Lab view: pick a coin, compare every bin placement on paper, follow the AUTO variant.
import { esc } from "./depth.js?v=3";

import { say } from "./words.js?v=1";

const $ = sel => document.querySelector(sel);
let api, notify, refresh, last;

const signed = (v, digits = 4) => (Number.isFinite(v) ? `${v >= 0 ? "+" : ""}${v.toFixed(digits)}` : "—");
const tone = v => (v > 0 ? "pos" : v < 0 ? "neg" : "");
const MODE = { flip: "Balik jual", swap: "Swap ke SOL" };

function place(l) {
  return l.bins > 1 ? `bin −${l.offset} sampai −${l.offset + l.bins - 1}` : `bin −${l.offset}`;
}
const name = l => (l.offset ? `${MODE[l.oor_mode]} · ${place(l)}` : "");

function spark(curve) {
  if (curve.length < 2) return "";
  const values = curve.map(p => p[1]);
  const [lo, hi] = [Math.min(0, ...values), Math.max(0, ...values)];
  const y = v => (22 - ((v - lo) / Math.max(hi - lo, 1e-6)) * 20).toFixed(1);
  const points = values.map((v, i) => `${((i / (values.length - 1)) * 88 + 1).toFixed(1)},${y(v)}`).join(" ");
  return `<svg class="lab-spark" width="90" height="24" viewBox="0 0 90 24" aria-hidden="true"><line x1="0" x2="90" y1="${y(0)}" y2="${y(0)}" /><polyline points="${points}" /></svg>`;
}

function economics(c) {
  if (c.fee_pct == null) return "Nunggu data on-chain.";
  if (c.swap_cost_pct == null) return `Sekali lewat dapat ${c.fee_pct.toFixed(2)}%. Harga swap lagi nggak kebaca, jadi dihitung pakai fee pool ini.`;
  const cost = Math.max(0, c.swap_cost_pct);
  const edge = c.fee_pct - cost - c.bin_step_pct;
  return `Sekali lewat dapat ${c.fee_pct.toFixed(2)}%. Swap balik kena ${cost.toFixed(2)}%, dan turun satu bin rugi sekitar ${c.bin_step_pct.toFixed(2)}%. `
    + `Jadi cara swap ${edge >= 0 ? "untung" : "rugi"} ${Math.abs(edge).toFixed(2)}% tiap harga turun, belum gas.`;
}

function autoLine(c) {
  const leader = c.lanes.find(l => l.key === c.leader);
  if (!c.running) return "Berhenti. Hasilnya tetap di sini sampai koinnya dihapus.";
  if (c.warmup_left_sec) return `AUTO mulai ${Math.ceil(c.warmup_left_sec / 60)} menit lagi, setelah ngamatin semua cara.`;
  if (!leader) return "AUTO pegang SOL dulu. Nggak ada cara yang untung sejam terakhir.";
  return `AUTO lagi ngikut ${name(leader)}, sudah ${c.switches}× ganti.`;
}

const holdName = l => (l.max_hold_hours ? `Maks ${l.max_hold_hours} jam` : "Tanpa batas");

function holdLine(c) {
  const [base, ...longer] = c.holds;
  if (!base.cycles && longer.every(l => !l.cycles)) return "Belum ada yang keluar. Ketiganya pegang posisi yang sama sampai jam ke-4.";
  return `Dibanding maks 4 jam: ${longer.map(l => `${holdName(l)} ${signed(l.net_sol - base.net_sol)} SOL`).join(" · ")}.`;
}

function holdSection(c) {
  if (!c.holds.length) return "";
  const row = l => `<tr><td><strong>${holdName(l)}</strong><div class="pool-sub">paling lama ${l.longest_h.toFixed(1)} jam</div></td>
    <td class="r ${tone(l.net_sol)}"><strong>${signed(l.net_sol)}</strong><div class="pool-sub">${signed((100 * l.net_sol) / c.size_sol, 2)}%</div></td>
    <td>${spark(l.curve)}</td>
    <td class="r">${l.fees_sol.toFixed(4)}</td><td class="r">${l.costs_sol.toFixed(4)}</td>
    <td class="r">${l.wins}/${l.cycles}</td><td class="r">${l.rebalances}</td>
    <td>${l.side ? `Terbuka ${l.held_h.toFixed(1)} jam` : "Pegang SOL"}<div class="pool-sub">${esc(say(l.last_exit))}${l.excluded ? ` · ${l.excluded} datanya bolong` : ""}</div></td></tr>`;
  return `<div class="lab-hold"><h3>Tes lama hold <span class="muted mono">${Math.max(0, (Date.now() / 1000 - c.hold_since) / 3600).toFixed(1)} jam</span></h3>
    <p><strong>${holdLine(c)}</strong></p>
    <p class="muted">Posisi dan waktunya sama persis, yang beda cuma lama hold. Take profit dan trailing mati di sini, stop loss tetap jalan.</p>
    <div class="tablewrap"><table class="stack"><thead><tr><th>Lama hold</th><th class="r">Hasil SOL<small>kalau ditutup sekarang</small></th><th>Grafik</th>
      <th class="r">Fee</th><th class="r">Biaya</th><th class="r">Untung<small>dari yang selesai</small></th><th class="r">Pindah bin</th><th>Posisi<small>terakhir keluar</small></th></tr></thead>
      <tbody>${c.holds.map(row).join("")}</tbody></table></div></div>`;
}

function coinSection(c) {
  const auto = c.lanes.find(l => l.key === "auto");
  const fixed = c.lanes.filter(l => l.key !== "auto").sort((a, b) => b.net_sol - a.net_sol);
  const row = l => `<tr class="${l.key === "auto" ? "selected" : ""}">
    <td><strong>${l.key === "auto" ? "AUTO" : name(l)}</strong><div class="pool-sub">${l.key === "auto" ? esc(name(l)) || "pegang SOL" : l.key === c.leader ? "★ terbaik sejam terakhir" : ""}</div></td>
    <td class="r ${tone(l.net_sol)}"><strong>${signed(l.net_sol)}</strong><div class="pool-sub">${signed((100 * l.net_sol) / c.size_sol, 2)}%</div></td>
    <td>${spark(l.curve)}</td>
    <td class="r">${l.fees_sol.toFixed(4)}</td><td class="r">${l.costs_sol.toFixed(4)}</td>
    <td class="r">${l.wins}/${l.cycles}</td>
    <td class="r">${l.rebalances}<div class="pool-sub">${l.swaps}× swap</div></td>
    <td>${l.side ? `${l.side === "BID_SOL" ? "Beli" : "Jual"} di ${l.from_active.map(o => (o > 0 ? `+${o}` : o)).join(", ")}` : "Pegang SOL"}
      <div class="pool-sub">${esc(say(l.last_exit))}${l.excluded ? ` · ${l.excluded} datanya bolong` : ""}</div></td></tr>`;
  return `<div class="arena-section" data-id="${esc(c.id)}">
    <div class="arena-title"><h2>${esc(c.symbol)}</h2><span class="badge badge-info">PAPER ${c.size_sol} SOL per cara</span>
      <span class="muted mono">${((Date.now() / 1000 - c.started_at) / 3600).toFixed(1)} jam${c.observed_at ? ` · data ${Math.max(0, Math.round(Date.now() / 1000 - c.observed_at))} dtk lalu` : ""}</span>
      <span class="spacer"></span>
      ${c.running ? `<button type="button" class="btn lab-stop" data-id="${esc(c.id)}">Stop dan tutup</button>`
        : `<button type="button" class="btn lab-remove" data-id="${esc(c.id)}">Hapus</button>`}</div>
    ${c.warnings.length ? `<div class="refusal"><b>Hati-hati</b>${esc(c.warnings.map(say).join(" "))}</div>` : ""}
    <p><strong>${autoLine(c)}</strong></p>
    <p class="muted">${economics(c)}</p>
    <div class="tablewrap"><table class="stack"><thead><tr><th>Cara<small>waktu keluar range</small></th><th class="r">Hasil SOL<small>kalau ditutup sekarang</small></th><th>Grafik</th>
      <th class="r">Fee</th><th class="r">Biaya</th><th class="r">Untung<small>dari yang selesai</small></th><th class="r">Pindah bin</th><th>Posisi<small>terakhir keluar</small></th></tr></thead>
      <tbody>${row(auto)}${fixed.map(row).join("")}</tbody></table></div>
    ${holdSection(c)}</div>`;
}

export function renderLab(data, pools) {
  if (data) last = data;
  if (pools) hydratePicker(pools);
  if (!last || $("#view-lab").hidden) return;
  const focused = document.activeElement?.closest?.("#labRoot button")?.dataset.id;
  $("#labNote").textContent = `Bandingin cara naruh bin di satu koin, ${last.coins.length} dari ${last.max_coins} koin`;
  $("#labRoot").innerHTML = `
    ${last.error ? `<div class="refusal" role="alert"><b>Coin Lab nggak bisa jalan</b>${esc(last.error)}</div>` : ""}
    ${last.feed_error && last.coins.length ? `<div class="refusal"><b>Data lagi bermasalah</b>${esc(last.feed_error)}</div>` : ""}
    ${last.coins.map(coinSection).join("") || `<div class="state-box"><h3>Pilih koin buat dites</h3>
      <p>Delapan cara naruh bin jalan bareng di data live yang sama dan masuk lagi sendiri. Setelah 30 menit, AUTO ngikut yang terbaik sejam terakhir. Ada juga tes hold 4 jam, 24 jam, dan tanpa batas.</p></div>`}
    ${last.coins.length ? `<p class="muted lab-foot">Cara di urutan teratas selalu kelihatan lebih bagus dari aslinya karena dipilih belakangan. Nilai dari AUTO.</p>` : ""}`;
  for (const b of document.querySelectorAll(".lab-stop")) b.addEventListener("click", () => act("/api/lab/stop", { id: b.dataset.id }, "Semua posisi paper lagi ditutup"));
  for (const b of document.querySelectorAll(".lab-remove")) b.addEventListener("click", () => act("/api/lab/remove", { id: b.dataset.id }, "Koin dihapus. Hasilnya tetap tercatat."));
  if (focused) document.querySelector(`#labRoot button[data-id="${focused}"]`)?.focus();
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
    await api(path, { method: "POST", body: JSON.stringify(body) });
    notify(message);
    await refresh();
  } catch (err) {
    notify(err.message);
  }
}

export const startLab = (pool, size) => act("/api/lab/start", { pool, size_sol: size }, "Coin Lab mulai jalan di paper");

export function initLab(tools) {
  ({ api, notify, refresh } = tools);
  $("#labForm").addEventListener("submit", e => {
    e.preventDefault();
    startLab($("#labPool").value, Number($("#labSize").value));
  });
}

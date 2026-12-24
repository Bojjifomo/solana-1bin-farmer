// Price chart in the coin detail. The library is vendored (Apache-2.0) and only loaded when a chart is needed.
const LIB = "/vendor/lightweight-charts-4.2.3.js";
let loading, chart, series, lines = [], shown;
const host = document.createElement("div");
host.className = "chart-host";
host.setAttribute("role", "img");

const library = () => (loading ??= new Promise((resolve, reject) => {
  const tag = document.createElement("script");
  tag.src = LIB;
  tag.onload = () => resolve(window.LightweightCharts);
  tag.onerror = () => { loading = null; reject(new Error("Grafik gagal dimuat")); };
  document.head.append(tag);
}));

/** Tiny token prices need significant digits, not decimals. */
export function price(v) {
  if (!(v > 0)) return "0";
  if (v >= 1) return v.toFixed(3);
  const zeros = Math.floor(-Math.log10(v));
  return zeros < 4 ? v.toFixed(zeros + 4) : `0.0${String(zeros).replace(/\d/g, d => "₀₁₂₃₄₅₆₇₈₉"[d])}${v.toFixed(zeros + 4).slice(2 + zeros)}`;
}

async function draw(pool, candles, range) {
  const lib = await library();
  const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  if (!chart) {
    chart = lib.createChart(host, {
      autoSize: true, localization: { locale: "id-ID", priceFormatter: price },
      layout: { background: { color: css("--surface-1") }, textColor: css("--muted"), fontSize: 11, attributionLogo: false },
      grid: { vertLines: { visible: false }, horzLines: { color: css("--line") } },
      rightPriceScale: { borderVisible: false }, handleScroll: { vertTouchDrag: false },
      timeScale: { timeVisible: true, borderVisible: false, tickMarkFormatter: t => new Date(t * 1000).toLocaleTimeString("id-ID", { hour: "2-digit", minute: "2-digit" }) },
    });
    series = chart.addCandlestickSeries({ upColor: css("--green"), downColor: css("--red"), wickUpColor: css("--green"), wickDownColor: css("--red"), borderVisible: false,
      priceFormat: { type: "custom", minMove: 1e-12, formatter: price } });
  }
  series.setData(candles);
  for (const l of lines) series.removePriceLine(l);
  lines = range.map(r => series.createPriceLine({ price: r.price, title: r.title, color: css("--accent"), lineWidth: 1, lineStyle: 2 }));
  if (shown !== pool) setTimeout(() => chart.timeScale().fitContent(), 60);  // Only for a new coin, once the slot has its size.
  shown = pool;
}

/** `slot` is replaced on every render, so the chart itself moves into the new one and keeps its zoom. */
export function renderChart(slot, { pool, entry, step, offset, title }) {
  const candles = entry?.candles;
  if (!candles?.length) {
    slot.innerHTML = `<p class="muted">${entry?.error ? "Grafik nggak bisa dimuat." : candles ? "Belum ada data harga buat koin ini." : "Memuat grafik…"}</p>`;
    return;
  }
  const last = candles[candles.length - 1].close, first = candles[0].open;
  const move = (last / first - 1) * 100, hours = Math.max(1, Math.round((candles[candles.length - 1].time - candles[0].time) / 3600));
  host.setAttribute("aria-label", `Harga ${hours} jam terakhir, ${move.toFixed(1)}%`);
  slot.innerHTML = `<div class="chart-head"><span class="mono">${price(last)} SOL</span><span class="mono ${move >= 0 ? "pos" : "neg"}">${move >= 0 ? "+" : ""}${move.toFixed(1)}% dalam ${hours} jam</span></div>
    <p class="chart-credit">Garis putus-putus: perkiraan posisi bin lu. Grafik oleh <a href="https://www.tradingview.com/" target="_blank" rel="noopener">TradingView</a></p>`;
  slot.children[0].after(host);
  const range = [{ price: last * (1 + step) ** offset, title }];
  draw(pool, candles, range).catch(err => { slot.innerHTML = `<p class="muted">${err.message}</p>`; });
}

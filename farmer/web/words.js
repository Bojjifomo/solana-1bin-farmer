// Short codes from the scanner and engine, in plain words. Unknown text is shown unchanged.
const WORDS = [
  [/^ratio ([\d.]+)x < ([\d.]+)x$/, "Fee cuma $1× bin step"], [/^cheaper pool.*/i, "Ada pool yang lebih murah"], [/^freefall dump$/, "Harga lagi jatuh"],
  [/^fee ([\d.]+)% low$/, "Fee $1% kekecilan"], [/^bin (\d+)bps wide$/, "Bin step kelebaran"], [/^MC low$/, "Market cap kekecilan"], [/^MC high$/, "Market cap kebesaran"],
  [/^TVL low$/, "TVL kekecilan"], [/^Vol 1h low$/, "Volume sepi"], [/^crowded active bin$/, "Bin aktif sudah rame"], [/^IL cover (\d+)m slow$/, "Balik modal lama ($1 mnt)"],
  [/^Low edge$/, "Fee ketipisan"], [/^Wait for setup$/, "Tunggu momen"], [/^RED SPIKE DUMP$/, "Lagi dibuang ramai-ramai"], [/^PARABOLIC NEW$/, "Koin baru, naik gila-gilaan"], [/^RATIO < 1.8x$/, "Fee ketipisan"],
  [/^Asymmetrical ([\d.]+)x · IL cover ([\d.]+)m$/, "Fee $1× bin, balik modal $2 mnt"], [/^Edge ([\d.]+)x · IL ([\d.]+)m$/, "Fee $1× bin, balik modal $2 mnt"],
  [/^Asymmetrical fee edge ([\d.]+)x \((\d+) bps \/ ([\d.]+)% (eff|base)\)$/, "Fee $3%, $1× lebih besar dari bin step"], [/^Fee\/BinStep ([\d.]+)x di bawah minimal ([\d.]+)x$/, "Fee cuma $1× bin step, minimal $2×"],
  [/^Fee Monopoly.*/, "Nggak ada pool yang lebih murah"], [/^Ada pool kompetitor lebih murah \((.*)\)$/, "Ada pool yang lebih murah ($1)"],
  [/^IL Breakeven cepat: ([\d.]+) menit.*/, "Balik modal cepat, sekitar $1 menit"], [/^IL Breakeven moderat: ([\d.]+) menit.*/, "Balik modal sedang, sekitar $1 menit"], [/^IL Breakeven lambat \((\d+)m\).*/, "Volume terlalu tipis, balik modalnya lama"],
  [/^Transfer tax belum terverifikasi.*/, "Pajak token belum pasti. Paper aman, live belum"], [/^Larangan keras: [^—]*— /, "Jangan masuk: "],
  [/^Unknown transfer tax or unsupported token program$/, "pajak token belum pasti"], [/^Unverified or incomplete bin depth$/, "isi bin belum kebaca"], [/^Air pocket below bid$/, "di bawah bid kosong"], [/^Active SOL depleted$/, "SOL di bin aktif habis"],
  [/^Variable fee unknown$/, "fee variabel belum kebaca"], [/^Base fee disagreement$/, "data fee beda-beda"], [/^Toxic flow proxy$/, "arus jual mencurigakan"], [/^Missing pool flow$/, "arus transaksi belum kebaca"],
  [/^Stale or missing timestamps$/, "datanya basi"], [/^Missing or divergent reference price$/, "harga acuan nggak cocok"], [/^Size uneconomic or cost inputs missing$/, "modal nggak nutup biaya"], [/^Fresh scan required$/, "perlu scan baru"], [/^Sample data$/, "ini koin contoh"],
  [/^Transfer tax is unverified and is not charged here\..*/, "Pajak token belum pasti dan nggak dihitung di sini. Cek tokennya sebelum live."],
  [/^RATIO < 1.8x: .*?([\d.]+)x.*/, "Fee cuma $1× bin step, terlalu tipis."],
  [/^TP hit \(([+-][\d.]+%).*/, "Take profit di $1"], [/^SL hit \(([+-][\d.]+%).*/, "Stop loss di $1"], [/^TSL hit \(peak ([+-][\d.]+%), now ([+-][\d.]+%).*/, "Trailing, turun dari $1 ke $2"],
  [/^Manual close$/, "Ditutup manual"], [/^Max hold reached \(([\d.]+)h.*/, "Batas waktu hold ($1 jam)"], [/^Lab stopped$/i, "Tes distop"],
];

export function say(text) {
  const raw = String(text ?? "");
  for (const [pattern, words] of WORDS) if (pattern.test(raw)) return raw.replace(pattern, words);
  return raw;
}

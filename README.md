# Solana 1-Bin Farmer (Meteora DLMM)

Self-hosted **1-Bin Zero-Swap Auto-Compound Farmer** and **Active-Bin Opportunity Screener** for Solana Meteora DLMM pools.

Built on proven Meteora SDK patterns from `Bojjifomo/LP-Terminal`, redesigned specifically around tight-range (`1–15 bin`) positive-EV farming:

- **Active-Bin Opportunity Radar**: Ranks SOL-quoted Meteora DLMM pools by `Fee / BinStep` ratio (`>= 1.0x`, sweet spot `2.0x` such as `100 bps / 2% fee` or `80 bps / 2% fee`), on-chain `Active Bin TVL`, `Est. Yield/hr`, crowding ratio, and Token-2022 transfer tax detection.
- **Zero-Swap Ping-Pong Rebalancer**: Never swaps during farming. Opens single-sided SOL below active price (`BID_SOL`), flips converted Token above active price (`ASK_TOKEN`) on downward crossing, and flips back to `BID_SOL` on upward bounce. Jupiter swap runs only on final `Close` (optional).
- **Dual-Side Fee Stacking (Auto-Compound)**: Every rebalance automatically stacks accrued SOL fees (+ queued `+ SOL` top-ups) into the next `BID_SOL` position and Token fees into the next `ASK_TOKEN` position.
- **Risk Guardrails**: Anti-whipsaw confirmation delay (`rebalance_delay_sec`), Take Profit, Stop Loss, Trailing Stop (`TSL drop% after trigger%`), Max Consecutive Down-Flips circuit breaker, and default `Dry-Run / Paper Mode`.
- **Journal & Telegram Alerts**: Closed tasks log True Net PnL, stacked fees, and tx costs to `data/journal.jsonl` with CSV export and optional Telegram sniper alerts.

---

## Quick Start

### 1. Paper / Dry-Run Mode (Zero Dependencies — Python 3.12 Stdlib Only)
```bash
python3 -m farmer web --port 8877
```
Open `http://127.0.0.1:8877`.

Run a one-shot CLI scan:
```bash
python3 -m farmer scan
```

### 2. Enable Live Meteora DLMM Execution (Optional)
```bash
cd farmer/executor
npm install
cd ../..
cp .env.example .env
# Fill SOLANA_RPC_URL (Helius/Triton) and SOLANA_PRIVATE_KEY in .env
```

Keep `~0.042 SOL` per open task for Meteora position rent (returned on Close) plus `0.05 SOL` for network/priority fees.

---

## Verification

```bash
FARMER_OFFLINE=1 python3 -m unittest discover -s farmer/tests -v
node --check farmer/executor/farmer_tx.mjs
node --check farmer/web/app.js
```

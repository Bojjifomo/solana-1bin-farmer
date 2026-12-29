# Solana 1-Bin Farmer (Meteora DLMM)

Self-hosted **1-Bin Zero-Swap Auto-Compound Farmer** and **Active-Bin Opportunity Screener** for Solana Meteora DLMM pools.

Built on proven Meteora SDK patterns from `Bojjifomo/LP-Terminal`, redesigned specifically around tight-range (`1–15 bin`) positive-EV farming:

- **Active-Bin Opportunity Radar**: Ranks SOL-quoted Meteora DLMM pools by `Fee / BinStep` ratio (`>= 1.0x`, sweet spot `2.0x` such as `100 bps / 2% fee` or `80 bps / 2% fee`), on-chain `Active Bin TVL`, `Est. Yield/hr`, crowding ratio, and Token-2022 transfer tax detection.
- **Zero-Swap Ping-Pong Rebalancer**: Never swaps during farming. Opens single-sided SOL below active price (`BID_SOL`), flips converted Token above active price (`ASK_TOKEN`) on downward crossing, and flips back to `BID_SOL` on upward bounce. Jupiter swap runs only on final `Close` (optional).
- **Dual-Side Fee Stacking (Auto-Compound)**: Every rebalance automatically stacks accrued SOL fees (+ queued `+ SOL` top-ups) into the next `BID_SOL` position and Token fees into the next `ASK_TOKEN` position.
- **Risk Guardrails**: Anti-whipsaw confirmation delay (`rebalance_delay_sec`), Take Profit, Stop Loss, Trailing Stop (`TSL drop% after trigger%`), Max Consecutive Down-Flips circuit breaker, and default `Dry-Run / Paper Mode`.
- **Paper Arena & Strategy Lock**: Four presets trade the same live pools on paper with diluted fees, delayed landings and itemised costs. A preset has to pass a two-stage gate before it can be locked without a written override.
- **Journal & Telegram Alerts**: Closed tasks log True Net PnL, stacked fees, and tx costs to `data/journal.jsonl` (live) or `data/paper_journal.jsonl` (paper) with CSV export and optional Telegram sniper alerts.

---

## Quick Start

### 1. Paper / Dry-Run Mode (Zero Dependencies — Python 3.12 Stdlib Only)
```bash
python3 -m farmer web --port 8877
```
Open `http://127.0.0.1:8877`.

The app has four menu entries. The interface is in casual Indonesian, trading terms stay in English.

| Menu | What it is for |
|---|---|
| **Beranda** | The one thing to do next, study progress, coins that pass the filter, open positions |
| **Cari koin** | All scanned coins with a verdict, price chart, liquidity per bin and the start form |
| **Posisi** | Open positions (**Terbuka**) and closed ones (**Riwayat**) |
| **Riset** | Model Study, Coin Lab, Paper Arena, Backtest |

Keys `1` to `4` switch menus and `/` searches. The address keeps the open view and coin, so refresh and Back work.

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
FARMER_OFFLINE=1 python3 scripts/check_layout.py        # needs Playwright + Chromium
FARMER_OFFLINE=1 python3 scripts/check_arena_layout.py
```

## Backlog

Press **Backlog** in the header when something breaks. It keeps today's errors, slow steps, actions and your
own notes in `data/backlog.json`, and replaces that file at local midnight.

1. Write what you saw and press **Save note**.
2. Press **Copy laporan buat Claude** and paste it into the chat the same day.

Private keys, RPC URLs, bot tokens and anything that looks like one are removed before saving. Do not type a
seed phrase into a note, because ordinary words cannot be recognised as a secret.

**Gladi live** (live rehearsal) builds the real opening transaction and has the chain simulate it. It never signs or sends.
It needs a public address that holds SOL. It does not test landing, rebalancing or closing.

A red bar appears when the server still runs older code than the files on disk.

## Model Study

Open **Riset > Model Study** and press **Mulai studi** once. It then runs day and night on paper, also after a restart.

- Seven methods trade every coin at the same time on the same data. The base copies the median of two public
  1-bin wallets: 1.5 SOL, one bin under the price, no swaps, 10% stop loss. The other six each change one thing.
- It picks coins by itself, up to ten at a time, at random. Half are calm, half are not.
- Every coin runs for 8 hours and is marked at 1, 2, 4 and 8 hours. Comparisons use the 4-hour mark.
- Fees are measured, not guessed. Each bin on chain counts the fees it paid, so trades that went back and forth
  between two reads are included. One RPC call reads all coins.
- **Calon pola**: the first 40 coins suggest one rule, a method plus at most one coin trait. The rule is then fixed
  and tested only on coins that come after. It is confirmed or rejected after at most 40 matching coins.
- A trait or method counts as **Jelas** only when it is very unlikely to be luck.
- Trials cut short by a restart longer than 15 minutes are thrown away. Results from before fees were measured are
  kept apart and not mixed in.
- Most new coins are Token-2022, whose transfer tax cannot be verified. They are tested and marked, but this bot
  refuses them live. Coins with a known transfer tax are skipped.
- **Per cara**, **Per koin** and **Ciri koin** list methods, coins and entry traits. Click a row for its detail.
- **Copy laporan** gives the full result to paste into the chat.

## Coin Lab

Pick any coin from a live scan, set a size and start the test. Up to six coins run at once. Everything is on paper.

- **Per koin** compares every coin tested so far with every placement. **Per cara** ranks the placements over all
  those coins. Click a row for the price chart with the bins that were open, the result over time and closed positions.
- Results stay in the comparison after a coin is removed. Each token counts once, with its longest run of at least
  one hour. A verdict needs ten coins.
- Fees are measured on chain, as in Model Study. Runs started before that was added are listed as **fee lama** and
  are left out of the comparison, because their fees were too low. Test those coins again.
- **Copy laporan** gives the compiled result to paste into the chat.

- Eight placements run at once on the same data: 1, 2 or 3 bins below the active bin, or 3 bins wide,
  each with two answers to going out of range. **Balik jual** offers the token one bin up and pays no
  swap. **Swap ke SOL** sells the token and reopens the bid under the new price.
- Every variant re-enters by itself, after 10 minutes in SOL if it just closed at a loss.
- **AUTO** starts after 30 minutes and copies whichever variant gained most over the last hour. It holds
  SOL when none gained. It never sees the future, so judge a coin by AUTO, not by the top row.
- A position is out of range only once price has left its bin, which is `min_oos_bins: 2` in the farmer
  settings. At 1, the farmer already moves when price enters the bin, before the full fee is earned.
- Swaps are charged at a live Jupiter quote. Without one, they pay this pool's own fee plus depth.
- TP, SL, trailing stop, max hold and the down-flip limit come from your farmer settings when you start.
- Hand-picked coins may fail the safety checks. The lab then warns but still runs.
- **Max hold test:** the same one-bin flip placement runs three more times, closed after 4 hours, after
  24 hours, or never by time. The three share every landing delay and have no take profit or trailing stop,
  so only the hold time differs. Stop loss and the down-flip limit still close them. AUTO ignores these lanes.
  They cost no extra RPC calls. Let a coin run for more than a day, and compare several coins.
- The lab shares the arena's RPC budget. All its coins are read in one RPC call.

Lab results never count toward graduation. The live executor has no swap-and-re-enter mode.

## Paper Arena

The arena is off until you press **Start arena**. It needs live market data, the executor's
`npm install` and a `SOLANA_RPC_URL` for on-chain depth. It never signs or sends anything, and
its cycles do not appear in `/api/tasks`.

| Preset | Entry | Exit |
|---|---|---|
| A Strict Wall | ratio >= 1.8x, support wall >= 1.5x, no air pocket | TP 20, SL -10, 6s delay |
| B Conservative | ratio >= 1.8x | TP 12, SL -6, 15s delay |
| C Crowding Exit | same as A | A, plus exit when bin share falls 35% |
| D Control | asymmetrical filter only | your current farmer settings, or a custom edit |

How a paper cycle is priced:

- Fees come only from observed composition changes and full bin crossings, diluted by the depth
  already in the bin. Trades between two observations are shown as "not credited".
- Unknown fee or protocol share earns zero and excludes the cycle. Excluding over 20% blocks graduation.
- Every leg lands 6 to 12 seconds later at the price observed then.
- Exits pay this pool's own effective fee plus the walk through observed SOL bins.
- The parallel 1.5x ledger uses 1.5x costs, the full 12s delay and the base fee only.
- Each closed cycle is rebuilt by `replay_tape`. A mismatch excludes it. Fills are kept under
  `data/paper_fills/` and can be replayed from the command line.

Graduation:

1. **Qualified**: 20+ cycles on 5+ tokens, positive net, positive net without the best token and
   without the best cycle, profit factor >= 1.25, drawdown <= 10% of bankroll.
2. **Confirmed**: 30 new cycles on 10+ tokens the preset never traded before, same checks plus a
   token-block bootstrap p <= 0.10. It is evaluated once. Failing it means **Rejected**.

Changing params, size or cost settings starts a new version with zero cycles. Locking writes
`data/locked_strategy.json`, prefills new task forms and nothing else. It never changes
`dry_run`. Locking before Confirmed needs a written reason, which is stored with the lock.

Paper results can still differ from live ones. Deposits by other LPs can look like trading flow,
and RPC gaps hide some movement. A confirmed preset is evidence, not a guarantee.

`arena.daily_rpc_call_cap` (default 50000) paces on-chain reads over the UTC day. Between them the
arena uses Meteora's price feed and never invents depth.

## Network access

The dashboard answers this machine and Tailscale (`100.64.0.0/10`) only. Other clients get 403.

- `FARMER_ALLOWED_CLIENTS=192.168.1.0/24` adds networks, for example a phone on home Wi-Fi.
- `FARMER_ALLOWED_HOSTS=farm.lan` adds hostnames. IP addresses, `localhost`, `*.local` and `*.ts.net` already work.

If `data/settings.json` is damaged, the app keeps polling open tasks with safe defaults, turns
auto-spawn and the arena off, and refuses live opens until you reset settings. The damaged file is kept.

## Safety and research workflow

Paper mode remains the default. Price-only simulations earn zero fees. Live writes require
explicit `FARMER_LIVE=1`, a verified legacy SPL mint, an enabled live task with a negative
stop loss, and the executor dependencies. Offline mode vetoes execution. Use one process
and a dedicated wallet without existing WSOL accounts. Keep the dashboard on loopback.
If a task shows `requires_attention`, stop automatic actions and reconcile every signature,
position and mint delta against confirmed transaction metadata, including partially completed
legs. Records are in the selected data directory under `intents/<operation_id>.jsonl`.
Do not delete those records or reopen a position based solely on blockhash expiry.
A failed swap can leave unsold inventory after the position closes.

### Passive observation on a Mac mini

Install the executor dependencies per Quick Start for read-only depth. In the local
settings overlay (`data/settings.json` by default), merge `{"recorder":{"enabled":true}}`.
Leave live mode off. Run `python3 -m farmer web --host 127.0.0.1` with access to the market
APIs and RPC. Offline mode always disables recording. Sample 3–7 days before reviewing
coverage and missingness. Daily files use UTC under `data/tape/`. Files older than
`recorder.retention_days` (14) or beyond `recorder.max_mb` (4096) are deleted, oldest first.
Copy anything you want to keep. The recorder samples at
scan cadence, so markouts use the first later scan at or beyond each horizon with actual
elapsed seconds. Pending labels are in memory and expire on restart. Bins may be missing
outside the inspected cohort. Scan times describe receipt of API data, not exchange latency.

The risk thresholds and size model in `config.json` are adjustable assumptions.
The modeled hourly return allocates a fraction of hourly volume to the target bid, applies
its hypothetical share, subtracts protocol share, adverse markout, expected exit slippage,
network fees, priority and rent carry. Rent principal is separately reserved. The minimum
solves the lower break-even size including dilution. The crowding signal compares estimated
ownership of the same target bin across ordered observations. Automatic crowding exits
are opt-in. Flow toxicity is a heuristic from pair activity and observed venue share.

### Replay and validation

Run `FARMER_OFFLINE=1 python3 -m farmer.core.backtester --stress` for synthetic stress or
`FARMER_OFFLINE=1 python3 -m farmer.core.backtester data/tape/*.jsonl fills.jsonl` for
external decoded fills. Snapshots and later markouts alone are unscorable. Supply a separate
JSONL row for each filled bin with the following fields. Use one distinct cycle ID per mint
and campaign, normalized SOL per token prices and Unix seconds.

- Identity and timing use `kind="swap"`, `token_mint`, `pool`, `cycle_id`, `slot`, `sequence`,
  `bin_id`, `ts`, `decision_ts`, `signal_ts`, nonnegative `signal` (higher is better),
  and `terminal=true` on the last event only.
- Use `capital_sol`, `start_mid`, `mid`, `bin_price`, `volume_token`, LP `side` (buy or sell),
  pre-swap `bin_supply` and `owned_supply`, `markout_ts` and `markout_price`.
- Record total bin LP fees net of protocol share as `base_fee_sol` and `variable_fee_sol`.
  Allocate task-specific `gas_sol` (excluding priority), `priority_sol`, `slippage_sol`,
  `tax_sol`, `rent_paid_sol` and `rent_refund_sol` once each across the relevant events.
  Include explicit zeros. Normalize accrued token fees to SOL at receipt. Markout loss
  is diagnostic and does not get charged a second time against inventory PnL.

Walk-forward validation fits the median signal threshold using only resolved prior cycles.
LOTO repeats this for each previously unseen mint. EV/hour uses summed exposure hours.
Confidence intervals resample mint-day blocks and are absent for fewer than two blocks.
Drawdowns summarize individual cycles. Hold assumes token exposure from the decision mid.
Small or selected samples cannot establish a profitable edge.

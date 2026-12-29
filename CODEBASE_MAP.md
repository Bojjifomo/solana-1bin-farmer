# Codebase map

Python 3.12 stdlib server, vanilla JS UI, optional Node executor for Solana. No build step.

## Data flow

```
Meteora / DexScreener / RugCheck -> core/api.py -> core/screener.py -> AppRuntime (web/server.py)
Node executor (read-only inspect) -> core/node_bridge.py ----^              |
                                                                            v
  positions thread -> core/engine.py  (tasks, live or dry-run)  -> journal.jsonl / paper_journal.jsonl
  scan thread      -> screener, recorder, auto-spawn
  arena thread     -> core/paper_arena.py -> core/paper_sim.py  -> paper_journal.jsonl (kind=arena)
                   -> core/coin_lab.py    -> core/paper_sim.py  -> paper_journal.jsonl (kind=lab)
                                          -> core/strategy_lock.py -> locked_strategy.json
```

## Backend (`farmer/core`)

| File | Owns |
|---|---|
| `engine.py` | `FarmerTask` lifecycle, live execution lock-out, TP/SL/TSL, lock-free `task_snapshot()`, `observe_price()` for paper tasks |
| `paper_sim.py` | Pure fill model: `Observation`, `CostModel`, `PaperCycle`, `exit_quote`. No I/O |
| `paper_arena.py` | Presets A to D, shared pools, both ledgers, RPC pacing (`LiveFeed`), persistence, scorecard snapshot |
| `backlog.py` | Today-only log of actions, errors, timings and notes. Redaction and the pasteable report |
| `rehearsal.py` | Live open path with `--dry-run`: checks, unsigned simulation, exit quote |
| `model_study.py` | Seven methods on self-picked coins around the clock, traits at entry, and one rule that later coins must confirm |
| `chain_feed.py` | Batched read-only DLMM reader for the study and the Coin Lab: one RPC call for all coins, with measured bin fees |
| `lab_history.py` | Compiles all Coin Lab runs, live and journaled, into coin and method comparisons and the report |
| `coin_lab.py` | Up to six user-picked coins, eight placements plus the walk-forward AUTO variant and the paired max-hold test, Jupiter read-only quotes |
| `strategy_lock.py` | `graduate()` verdict from journal rows, bootstrap, `StrategyLock` file, `entry_blocks()` |
| `screener.py`, `math1bin.py`, `ta.py` | Asymmetrical filter, fail-closed bans and tax checks, sizing math |
| `backtester.py` | Synthetic lab and `replay_tape`, the independent accounting check |
| `settings.py` | `config.json` plus `data/settings.json`, fail-closed load, limit validation, atomic writes |
| `journal.py`, `recorder.py` | Live and paper journals, bounded market tape |
| `node_bridge.py`, `farmer/executor/*.mjs` | Subprocess boundary, signing and transactions |

## Web (`farmer/web`)

| File | Owns |
|---|---|
| `server.py` | HTTP routes, Host / Origin / client checks, strict JSON, background threads, depth cache |
| `app.js` | State, menu groups and URL routing, refresh loop, Radar, launch form, Farmer, Backtest, Journal, settings |
| `arena.js` | Scorecard, equity and cost charts, checklist, lock dialog, preset D form |
| `home.js` | Beranda: picks the one next step, shortlist, open positions |
| `chart.js` | Price chart in the coin detail, with a line at the bin |
| `words.js` | Turns scanner and engine codes into plain Indonesian. Unknown text passes through |
| `vendor/` | TradingView lightweight-charts 4.2.3 (Apache-2.0), served locally |
| `backlog.js` | Notes, errors, timings, report copy, rehearsal form, browser error capture |
| `split.js` | Shared list-and-detail parts: sortable headers, figure strips, bars, SVG line charts, detail pane |
| `study.js` | Model Study controls, method, coin and trait lists with their details |
| `lab.js` | Coin Lab picker, coin and method comparison, coin detail with price and bin chart |
| `depth.js` | Per-bin histogram and shared `esc()` |
| `tokens.css`, `style.css` | Obsidian Pro tokens and components |

CSP is `default-src 'self'`. Inline scripts and `style=""` attributes are blocked, so use classes or SVG attributes.

Views sit in four menu groups (`GROUPS` in `app.js`). `table.stack` turns rows into cards on phones; labels come from the header.

`GET /api/pool/<address>/candles` returns eight hours of 5-minute bars priced in SOL, cached for 60 seconds, empty offline.

## Endpoints added for the arena

- `GET /api/arena`: scorecard snapshot, open and recent cycles, current lock
- `POST /api/arena/start`, `/api/arena/stop`: take entries, or drain
- `POST /api/arena/preset`: `{id: "D", name, params}`, or `params: null` to follow settings
- `GET /api/backlog`, `GET /api/backlog/report`, `POST /api/backlog/note`, `/client`, `/rehearse`
- `GET /api/lab`, `POST /api/lab/start` `{pool, size_sol}`, `POST /api/lab/stop` and `/api/lab/remove` `{id}`
- `POST /api/strategy/lock`: `{strategy_id, confirm: true, override_reason}`
- `POST /api/strategy/unlock`: `{confirm: true}`

## Runtime files (`data/`, never committed)

`farmer_tasks.json`, `intents/`, `journal.jsonl`, `paper_journal.jsonl`, `paper_arena.json`, `coin_lab.json`, `lab_runs/`, `model_study.json`, `backlog.json`, `paper_fills/`,
`locked_strategy.json`, `settings.json`, `watchlist.json`, `tape/`

## Conventions that are easy to break

- Bin ids in the engine and simulator are normalized: higher means a higher token price in SOL. For pools with SOL as
  token X that is the negated on-chain id, and Meteora's price has to be inverted.
- `step_task()` called directly treats a touch as a fill. Market-driven paper steps go through `observe_price()`, which
  requires a full crossing and a landing delay.
- `requires_attention` is written before every live transaction. `/api/tasks` shows the previous status with
  `in_flight: true` until that transaction returns.
- Flags listed in `EXCLUDING_FLAGS` remove a cycle from the evidence. They never remove it from the journal.

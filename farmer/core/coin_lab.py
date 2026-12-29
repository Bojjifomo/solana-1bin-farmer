"""Coin Lab: pick a coin and shadow-trade every bin placement on it at the same time (paper only).

All variants share one observation stream, so testing eight costs the same RPC calls as testing one.
Each variant re-enters by itself after every exit. The AUTO variant copies whichever fixed variant did
best over the recent window, and stays in SOL while none is ahead. AUTO only ever uses the past, so its
result is honest. The best fixed variant is picked in hindsight, so its result is flattering.

The hold test runs one placement three times with a different max hold. Its lanes share every landing delay
and have no take profit or trailing stop, so any difference between them comes from the hold time alone.
AUTO never follows them, because one hour of history cannot judge a hold of days.

Every closed cycle goes to the paper journal, which `lab_history` compiles across coins. The price path and the
ranges of a removed coin are kept in `lab_runs/`, so its chart can still be opened.

Lab cycles are research. They never count toward graduation and never touch FarmerEngine tasks.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Callable

from . import api
from .journal import JournalStore
from .paper_arena import LOST_POOL_SEC, OPEN_STATES, LiveFeed, closed_row, control_params
from .paper_sim import CostModel, Observation, PaperCycle, finite
from .settings import atomic_write_text

SOL_MINT = "So11111111111111111111111111111111111111112"
MAX_COINS = 6                # One batched read covers them all.
SAMPLE_SEC = 60
MAX_SAMPLES = 1440           # 24 hours
WARMUP_SEC = 30 * 60
LOOKBACK_SEC = 60 * 60
SWITCH_MARGIN = 0.001        # A new leader must be ahead by 0.1% of size, or AUTO keeps its bin.
LOSS_COOLDOWN_SEC = 10 * 60
QUOTE_SEC = 60

VARIANTS: dict[str, dict[str, Any]] = {
    f"{mode}-{key}": {"oor_mode": mode, "offset": offset, "bins": bins}
    for mode in ("flip", "swap")
    for key, offset, bins in (("1", 1, 1), ("2", 2, 1), ("3", 3, 1), ("wide", 1, 3))
}

HOLDS: dict[str, dict[str, Any]] = {
    key: {**VARIANTS["flip-1"], "max_hold_hours": hours, "take_profit_pct": None,
          "trailing_stop_trigger_pct": None, "trailing_stop_drop_pct": None}
    for key, hours in (("hold-4", 4.0), ("hold-24", 24.0), ("hold-none", None))
}
MAX_RANGES = 300             # Per lane, for the chart only.
MAX_RUNS = 100               # Charts kept of removed coins.
COMPACT_AT = 400             # Fills kept per open position before the tape is folded.


def new_lane() -> dict[str, Any]:
    return {"cycle": None, "closed_net": 0.0, "cycles": 0, "wins": 0, "rebalances": 0, "swaps": 0, "fees": 0.0,
            "costs": 0.0, "excluded": 0, "wait_until": 0.0, "curve": [], "last_exit": "", "longest_h": 0.0,
            "ranges": []}


def all_lanes(coin: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [*coin["lanes"].items(), *coin["holds"].items()]


def router_swap_cost(mint: str, tokens: float, decimals: int, price: float) -> float | None:
    """Percent lost selling `tokens` through Jupiter right now, against this pool's price. Read-only."""
    raw = int(tokens * 10**decimals)
    if raw <= 0 or price <= 0:
        return None
    quote = api.http_json(f"https://lite-api.jup.ag/swap/v1/quote?inputMint={mint}&outputMint={SOL_MINT}"
                          f"&amount={raw}&slippageBps=300", timeout=4.0, retries=1)
    if quote.get("inputMint") != mint or quote.get("outputMint") != SOL_MINT or str(quote.get("inAmount")) != str(raw):
        return None
    out = finite(quote.get("outAmount"))
    return 100 * (1 - out / 1e9 / (tokens * price)) if out and out > 0 else None


class CoinLab:
    FILE = "coin_lab.json"
    MAX_COINS = MAX_COINS
    CHART = True               # Keep the price path and every range a lane held.

    def __init__(self, data_dir: Path, journal: JournalStore, feed: LiveFeed,
                 swap_cost: Callable[..., float | None] = router_swap_cost):
        self.path = Path(data_dir) / self.FILE
        self.journal, self.feed, self._swap_cost = journal, feed, swap_cost
        self._lock = threading.RLock()
        self.coins: list[dict[str, Any]] = []
        self.error: str | None = None
        self._latest: dict[str, Observation] = {}
        self._quotes: dict[str, tuple[float, float | None]] = {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.coins = data["coins"]
            self._restore(data)
            for coin in self.coins:
                if "holds" not in coin:  # Saved before the hold test existed. A running coin starts it now.
                    coin["holds"] = {k: new_lane() for k in HOLDS} if coin["running"] else {}
                    coin["hold_since"] = time.time()
                for _, lane in all_lanes(coin):
                    lane["cycle"] = PaperCycle.from_dict(lane["cycle"]) if lane["cycle"] else None
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.coins, self.error = [], f"{self.FILE} is unreadable. Move it away to start again."

    def _save(self) -> None:
        coins = [{**c, **{group: {k: {**lane, "cycle": lane["cycle"].to_dict() if lane["cycle"] else None}
                                  for k, lane in c[group].items()} for group in ("lanes", "holds")}} for c in self.coins]
        atomic_write_text(self.path, json.dumps({"schema": 1, "coins": coins, **self._extra()}, allow_nan=False))

    # ---- what a subclass changes ---------------------------------------
    def _restore(self, data: dict[str, Any]) -> None:
        """Read back what `_extra` saved."""

    def _extra(self) -> dict[str, Any]:
        return {}

    def _new_lanes(self) -> dict[str, dict[str, Any]]:
        return {"lanes": {k: new_lane() for k in (*VARIANTS, "auto")}, "holds": {k: new_lane() for k in HOLDS}}

    def _params(self, key: str, leader: str | None) -> dict[str, Any] | None:
        """Placement and exits for one lane. None means it has nothing to follow yet."""
        return HOLDS.get(key) or VARIANTS.get(key) or (VARIANTS[leader] if leader else None)

    # ---- control -------------------------------------------------------
    def start(self, row: dict[str, Any], size_sol: float, cfg: dict[str, Any], rug: dict[str, Any]) -> dict[str, Any]:
        if not finite(size_sol) or not 0.01 <= size_sol <= 100:
            raise ValueError("Size must be between 0.01 and 100 SOL")
        with self._lock:
            if self.error:
                raise ValueError(self.error)
            if any(c["info"]["pool"] == row["pool"] for c in self.coins):
                raise ValueError("This pool is already in the lab")
            if len(self.coins) >= self.MAX_COINS:
                raise ValueError(f"The lab holds {self.MAX_COINS} coins. Remove one first.")
            limits = {k: v for k, v in control_params(cfg).items() if k not in ("bins", "crowding_drop_pct")}
            # At 1 a bid counts as out of range on entering its bin, before it has filled or earned its fee.
            limits["min_oos_bins"] = max(2, int(limits.get("min_oos_bins") or 1))
            warnings = [f"{b['label']}: {b['reason']}" for b in row.get("hard_bans") or []]
            if not rug.get("verified"):
                warnings.append("Transfer tax is unverified and is not charged here. Check the token before going live.")
            coin = {
                "id": uuid.uuid4().hex[:8], "size_sol": float(size_sol), "started_at": time.time(), "running": True,
                "info": {**{k: row[k] for k in ("pool", "symbol", "token_mint", "bin_step_bps", "sol_is_x")},
                         "tax_pct": rug.get("tax_pct") if rug.get("verified") else None},
                "limits": limits, "costs": asdict(CostModel.from_config(cfg)), "warnings": warnings,
                "leader": None, "switches": 0, "sampled_at": 0.0, "prices": [],
                # Fees read from the chain. Without it, trades between two reads are missing.
                "measured": hasattr(self.feed, "refresh"),
                **self._new_lanes(), "hold_since": time.time(),
            }
            self.coins.append(coin)
            self._save()
            return coin

    def _coin(self, coin_id: str) -> dict[str, Any]:
        coin = next((c for c in self.coins if c["id"] == coin_id), None)
        if not coin:
            raise ValueError("That coin is not in the lab")
        return coin

    def stop(self, coin_id: str) -> None:
        """No new entries. Open positions exit at the next observation, with full exit costs."""
        with self._lock:
            coin = self._coin(coin_id)
            coin["running"] = False
            for _, lane in all_lanes(coin):
                cycle = lane["cycle"]
                if cycle and cycle.status == "PENDING_OPEN":
                    lane["cycle"] = None
                elif cycle:
                    cycle.schedule("CLOSE", cycle.last_ts, CostModel(**coin["costs"]), "Lab stopped")
            self._save()

    def remove(self, coin_id: str) -> None:
        """Drop a coin from the view. Its closed cycles stay in the paper journal."""
        with self._lock:
            coin = self._coin(coin_id)
            if coin["running"]:
                raise ValueError("Stop this coin before removing it")
            self._keep_chart(coin)
            self.coins.remove(coin)
            self._save()

    def _keep_chart(self, coin: dict[str, Any]) -> None:
        folder = self.path.parent / "lab_runs"
        folder.mkdir(exist_ok=True)
        atomic_write_text(folder / f"{coin['id']}.json", json.dumps(self._chart(coin), allow_nan=False))
        for old in sorted(folder.glob("*.json"), key=lambda f: f.stat().st_mtime)[:-MAX_RUNS]:
            old.unlink()

    @staticmethod
    def _chart(coin: dict[str, Any]) -> dict[str, Any]:
        def thin(points: list) -> list:
            step = max(1, len(points) // 400)
            return [*points[:-1][::step], *points[-1:]]

        return {"prices": thin(coin.get("prices", [])),
                "lanes": {k: {"curve": thin(x["curve"]), "ranges": x.get("ranges", [])} for k, x in all_lanes(coin)}}

    def chart(self, coin_id: str) -> dict[str, Any]:
        """Price path, equity and ranges of one coin, running or removed."""
        with self._lock:
            coin = next((c for c in self.coins if c["id"] == coin_id), None)
            if coin:
                return self._chart(coin)
        empty = {"prices": [], "lanes": {}}
        if not re.fullmatch(r"[0-9a-f]{8}", coin_id):
            return empty
        try:
            return json.loads((self.path.parent / "lab_runs" / f"{coin_id}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return empty

    # ---- loop ----------------------------------------------------------
    def tick(self, cfg: dict[str, Any], now: float | None = None) -> None:
        if self.error or os.environ.get("FARMER_OFFLINE") == "1":
            return
        base, started = time.time() if now is None else now, time.monotonic()
        cap = int((cfg.get("arena") or {}).get("daily_rpc_call_cap", 50_000))
        with self._lock:
            coins = [c for c in self.coins if c["running"] or any(x["cycle"] for _, x in all_lanes(c))]
        if coins and hasattr(self.feed, "refresh"):
            self.feed.refresh([c["info"] for c in coins], now=base, cap=cap)
        for coin in coins:
            at = base + time.monotonic() - started
            with self._lock:
                landing = any(x["cycle"] and x["cycle"].pending_leg and at >= x["cycle"].pending_leg["land_ts"]
                              for _, x in all_lanes(coin))
            obs = self.feed.observe(coin["info"], now=at, cap=cap, urgent=landing)
            if obs:
                obs = replace(obs, swap_cost_pct=self._quote(coin, obs, landing))
            with self._lock:
                if coin not in self.coins:
                    continue
                if obs:
                    self._latest[coin["id"]] = obs
                    self._step(coin, obs)
                self._expire(coin, at)
        if coins:
            with self._lock:
                self._save()

    def _quote(self, coin: dict[str, Any], obs: Observation, landing: bool) -> float | None:
        """Fresh for every landing, else reused for a minute. None falls back to this pool's own fee."""
        at, cost = self._quotes.get(coin["id"], (0.0, None))
        if landing or obs.ts - at >= QUOTE_SEC:
            try:
                meta = self.feed._pool_meta(coin["info"]["pool"], obs.ts)
                token = meta.get("token_y" if coin["info"]["sol_is_x"] else "token_x") or {}
                decimals = token.get("decimals")
                cost = (self._swap_cost(obs.token_mint, coin["size_sol"] / obs.price, decimals, obs.price)
                        if isinstance(decimals, int) else None)
            except (RuntimeError, ValueError, TypeError, AttributeError):
                cost = None
            self._quotes[coin["id"]] = (obs.ts, cost)
        return cost

    def _step(self, coin: dict[str, Any], obs: Observation) -> None:
        costs = CostModel(**coin["costs"])
        self._pick_leader(coin, obs)
        for key, lane in all_lanes(coin):
            cycle = lane["cycle"]
            params = self._params(key, coin["leader"])
            if cycle:
                if key == "auto" and params:
                    cycle.params.update(params)  # Takes effect at the next placement.
                cycle.step(obs, costs)
                self._after_step(coin, key, lane)
            elif coin["running"] and params is not None and obs.verified and obs.ts >= lane["wait_until"]:
                cycle = PaperCycle(
                    cycle_id=uuid.uuid4().hex[:12], strategy_id=f"lab:{key}", ledger=costs.label, pool=obs.pool,
                    symbol=coin["info"]["symbol"], token_mint=obs.token_mint, size_sol=coin["size_sol"],
                    params={**coin["limits"], **params}, opened_at=obs.ts,
                    costs=coin["costs"], lag_seed=f"{coin['id']}:hold:{lane['cycles']}" if key in HOLDS else "")
                cycle.schedule("OPEN", obs.ts, costs)
                lane["cycle"] = cycle
            if self.CHART:
                self._track(lane, obs)
        if obs.ts - coin["sampled_at"] >= SAMPLE_SEC:
            coin["sampled_at"] = obs.ts
            coin["prices"] = [*coin.get("prices", []), [round(obs.ts), obs.price]][-MAX_SAMPLES:]
            for _, lane in all_lanes(coin):
                lane["curve"] = [*lane["curve"], [round(obs.ts), round(self._equity(coin, lane), 6)]][-MAX_SAMPLES:]

    @staticmethod
    def _track(lane: dict[str, Any], obs: Observation) -> None:
        """Remember where the lane's liquidity stood: [from, to, low, high, side]. `to` is None while it stands."""
        cycle, ranges, now = lane["cycle"], lane.setdefault("ranges", []), round(obs.ts)
        held = None
        if cycle and cycle.status == "OPEN" and cycle.bins:
            prices, half = [b["price"] for b in cycle.bins], (1 + obs.bin_step_bps / 10_000) ** 0.5
            held = [min(prices) / half, max(prices) * half, "bid" if cycle.side == "BID_SOL" else "ask"]
        last = ranges[-1] if ranges and ranges[-1][1] is None else None
        if last and last[2:] == held:
            return
        if last:
            last[1] = now
        if held:
            ranges.append([now, None, *held])
            del ranges[:-MAX_RANGES]

    def _after_step(self, coin: dict[str, Any], key: str, lane: dict[str, Any]) -> None:
        cycle = lane["cycle"]
        if cycle.status in OPEN_STATES:
            if len(cycle.fills) > COMPACT_AT:
                cycle.compact_tape()
            return
        lane["cycle"] = None
        if cycle.status != "CLOSED":
            return
        row = closed_row(cycle, "lab")
        self.journal.record({**row, "lab_id": coin["id"], "variant": key, "params": cycle.params,
                             "measured": bool(coin.get("measured"))})
        flow = cycle.waterfall()
        lane["closed_net"] += cycle.net_sol
        lane["cycles"] += 1
        lane["wins"] += cycle.net_sol > 0
        lane["rebalances"] += cycle.rebalances
        lane["swaps"] += cycle.swaps
        lane["fees"] += flow["gross_fee_sol"]
        lane["costs"] += self._cost(cycle)
        lane["last_exit"] = cycle.close_reason
        lane["longest_h"] = max(lane.get("longest_h", 0.0), (cycle.closed_at - cycle.opened_at) / 3600)
        lane["excluded"] += "replay_mismatch" in cycle.flags or "observation_gap" in cycle.flags
        if cycle.net_sol < 0:
            lane["wait_until"] = cycle.closed_at + LOSS_COOLDOWN_SEC

    @staticmethod
    def _cost(cycle: PaperCycle) -> float:
        return cycle.tx_sol + cycle.exit_slippage_sol + cycle.tax_sol + cycle.bin_array_rent_sol + cycle.rent_friction_sol

    def _expire(self, coin: dict[str, Any], now: float) -> None:
        for key, lane in all_lanes(coin):
            cycle = lane["cycle"]
            if not cycle or now - (cycle.last_ts or cycle.opened_at) < LOST_POOL_SEC:
                continue
            if cycle.status == "OPEN":
                cycle.expire(now, CostModel(**coin["costs"]))
                self._after_step(coin, key, lane)
            lane["cycle"] = None

    # ---- ranking -------------------------------------------------------
    def _equity(self, coin: dict[str, Any], lane: dict[str, Any]) -> float:
        """Closed results plus the open position valued as if it exited now."""
        cycle = lane["cycle"]
        mark = cycle.exit_value(CostModel(**coin["costs"]), self._latest.get(coin["id"])) if cycle else None
        return lane["closed_net"] + (mark or 0.0)

    def _recent(self, coin: dict[str, Any], key: str, now: float) -> float:
        lane = coin["lanes"][key]
        start = next((value for ts, value in lane["curve"] if ts >= now - LOOKBACK_SEC), 0.0)
        # Before the window has filled, the lane started from zero.
        if now - coin["started_at"] < LOOKBACK_SEC:
            start = 0.0
        return self._equity(coin, lane) - start

    def _pick_leader(self, coin: dict[str, Any], obs: Observation) -> None:
        if obs.ts - coin["started_at"] < WARMUP_SEC:
            return
        score = {k: self._recent(coin, k, obs.ts) for k in VARIANTS}
        best, current = max(score, key=score.get), coin["leader"]
        if score[best] <= 0:
            choice = None
        elif current and score[current] > 0 and score[best] - score[current] < SWITCH_MARGIN * coin["size_sol"]:
            choice = current
        else:
            choice = best
        if choice != current:
            coin["leader"], coin["switches"] = choice, coin["switches"] + bool(choice)

    # ---- view ----------------------------------------------------------
    def _lane_view(self, coin: dict[str, Any], key: str, lane: dict[str, Any], obs: Observation | None,
                   now: float) -> dict[str, Any]:
        c = lane["cycle"]
        is_open = bool(c and c.status == "OPEN")
        params = self._params(key, coin["leader"]) or {}
        held = max(0.0, now - c.opened_at) / 3600 if is_open else None
        return {
            "key": key, **params, "net_sol": round(self._equity(coin, lane), 6),
            "closed_net": round(lane["closed_net"], 6), "cycles": lane["cycles"], "wins": lane["wins"],
            "rebalances": lane["rebalances"] + (c.rebalances if c else 0),
            "swaps": lane["swaps"] + (c.swaps if c else 0),
            "fees_sol": round(lane["fees"] + (c.gross_fee_sol if c else 0), 6),
            "costs_sol": round(lane["costs"] + (self._cost(c) if c else 0), 6),
            "excluded": lane["excluded"], "last_exit": lane["last_exit"],
            "held_h": round(held, 2) if is_open else None,
            "longest_h": round(max(lane.get("longest_h", 0.0), held or 0.0), 2),
            "side": c.side if is_open else None,
            "from_active": [b["id"] - obs.active_bin for b in c.bins] if c and obs else [],
            "curve": lane["curve"][::max(1, len(lane["curve"]) // 60)],
        }

    def view(self, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        with self._lock:
            coins = []
            for coin in self.coins:
                obs = self._latest.get(coin["id"])
                rate = obs.lp_rate(False) if obs else None
                coins.append({
                    "id": coin["id"], "symbol": coin["info"]["symbol"], "pool": coin["info"]["pool"],
                    "size_sol": coin["size_sol"], "running": coin["running"], "started_at": coin["started_at"],
                    "token_mint": coin["info"]["token_mint"], "measured": bool(coin.get("measured")),
                    "warnings": coin["warnings"], "leader": coin["leader"], "switches": coin["switches"],
                    "warmup_left_sec": max(0, round(coin["started_at"] + WARMUP_SEC - now)),
                    "observed_at": obs.ts if obs else None, "bin_step_pct": coin["info"]["bin_step_bps"] / 100,
                    "fee_pct": round(100 * rate, 3) if rate is not None else None,
                    "swap_cost_pct": round(obs.swap_cost_pct, 3) if obs and obs.swap_cost_pct is not None else None,
                    "lanes": [self._lane_view(coin, k, lane, obs, now) for k, lane in coin["lanes"].items()],
                    "holds": [self._lane_view(coin, k, lane, obs, now) for k, lane in coin["holds"].items()],
                    "hold_since": coin["hold_since"],
                })
            return {"coins": coins, "max_coins": self.MAX_COINS, "error": self.error, "feed_error": self.feed.error}

"""Multi-preset shadow Paper Arena.

Every preset sees the same observations of the same pools. Each one runs two independent
ledgers: `1.0` (realistic) and `1.5` (pessimistic). The arena never touches FarmerEngine
tasks, never calls a signing action, and never appears in /api/tasks.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import api, node_bridge
from .backtester import replay_tape
from .journal import JournalStore
from .math1bin import (SUPERTREND_PERIOD, TREND_EMA_FAST_BARS, TREND_EMA_SLOW_BARS, TREND_GATE_OFF,
                       dual_ema_trend_pct, ema_step, supertrend_step)
from .paper_sim import (INDICATOR_BAR_SEC, CostModel, Observation, PaperCycle, bin_from_anchor, finite,
                        observation_from_chain, quote_price_sol, update_ohlc_bar, wall_metrics)
from .settings import LIMIT_RULES, atomic_write_text, clean_limits
from .strategy_lock import StrategyLock, entry_blocks, graduate, metrics, stress_badge

LEDGERS = ("1.0", "1.5")
PRESET_IDS = ("A", "B", "C", "D")
REPLAY_TOLERANCE_SOL = 1e-8
OPEN_STATES = ("PENDING_OPEN", "OPEN")
LOST_POOL_SEC = 3600
MAX_BARS = 120
MAX_BAR_POOLS = 32

INT_PARAMS = {"bins": (1, 5), "rebalance_delay_sec": (0, 600), "min_oos_bins": (1, 10),
              "max_consecutive_down_flips": (1, 50)}
FLOAT_PARAMS = {"max_hold_hours": (0.1, 72), "crowding_drop_pct": (1, 99),
                "min_effective_ratio": (0, 50), "min_wall_ratio": (0, 1000),
                "min_trend_pct": (-100, 100), "supertrend_mult": (0, 20)}
VALID_PARAMS = frozenset(INT_PARAMS) | frozenset(FLOAT_PARAMS) | frozenset(LIMIT_RULES) | {"refuse_air_pocket"}


def control_params(cfg: dict[str, Any]) -> dict[str, Any]:
    """Preset D mirrors the operator's current farmer settings, so A to C have a baseline."""
    farmer, micro = cfg.get("farmer") or {}, cfg.get("microstructure") or {}
    return {
        "bins": max(1, min(5, int(farmer.get("default_bins", 1)))),
        "rebalance_delay_sec": int(farmer.get("rebalance_delay_sec", 6)),
        "min_oos_bins": int(farmer.get("min_oos_bins", 1)),
        "max_consecutive_down_flips": int(farmer.get("max_consecutive_down_flips", 5)),
        "max_hold_hours": float(farmer.get("max_hold_hours") or 4.0),
        "crowding_drop_pct": (float(micro.get("crowding_drop_pct", 50))
                              if micro.get("crowding_exit_enabled") is True else None),
        "min_effective_ratio": None, "min_wall_ratio": None, "refuse_air_pocket": False,
        "min_trend_pct": finite(farmer.get("min_trend_pct")),
        "supertrend_mult": finite(farmer.get("supertrend_mult")),
        **{"take_profit_pct": None, "stop_loss_pct": None, "trailing_stop_trigger_pct": None,
           "trailing_stop_drop_pct": None},
        **clean_limits(farmer.get("default_limits")),
    }


def built_in_presets(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    common = {"bins": 1, "min_oos_bins": 1, "max_consecutive_down_flips": 5, "max_hold_hours": 4.0,
              "crowding_drop_pct": None, "min_effective_ratio": 1.8, "min_wall_ratio": None,
              "refuse_air_pocket": False, "min_trend_pct": None, "supertrend_mult": None,
              "take_profit_pct": 20.0, "stop_loss_pct": -10.0,
              "trailing_stop_trigger_pct": 10.0, "trailing_stop_drop_pct": 5.0, "rebalance_delay_sec": 6}
    strict = {**common, "min_wall_ratio": 1.5, "refuse_air_pocket": True}
    return {
        "A": {"name": "Strict Wall", "params": strict},
        "B": {"name": "Conservative", "params": {**common, "rebalance_delay_sec": 15, "stop_loss_pct": -6.0,
                                                 "take_profit_pct": 12.0}},
        "C": {"name": "Crowding Exit", "params": {**strict, "crowding_drop_pct": 35.0}},
        "D": {"name": "Control", "params": control_params(cfg)},
    }


def clean_params(patch: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    unknown = set(patch) - (set(base) | VALID_PARAMS)
    if unknown:
        raise ValueError(f"Unknown preset fields: {', '.join(sorted(unknown))}")
    out = {**base, **clean_limits(patch)}
    for key, (low, high) in {**INT_PARAMS, **FLOAT_PARAMS}.items():
        if key not in patch:
            continue
        if patch[key] in (None, "") and key in FLOAT_PARAMS:
            if key == "max_hold_hours":
                raise ValueError("max_hold_hours is required")
            out[key] = None
            continue
        value = finite(patch[key])
        if value is None or not low <= value <= high or (key in INT_PARAMS and value != int(value)):
            raise ValueError(f"{key} must be between {low} and {high}")
        out[key] = int(value) if key in INT_PARAMS else value
    if "refuse_air_pocket" in patch:
        if not isinstance(patch["refuse_air_pocket"], bool):
            raise ValueError("refuse_air_pocket must be true or false")
        out["refuse_air_pocket"] = patch["refuse_air_pocket"]
    return out


def _canonical(params: dict[str, Any]) -> dict[str, Any]:
    """Omit disabled optional indicator keys so no-op upgrades keep preset digests stable."""
    out = dict(params)
    min_trend = finite(out.get("min_trend_pct"))
    if min_trend is None or min_trend <= TREND_GATE_OFF:
        out.pop("min_trend_pct", None)
    st_mult = finite(out.get("supertrend_mult"))
    if st_mult is None or st_mult <= 0.0:
        out.pop("supertrend_mult", None)
    return out


def _digest(params: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(_canonical(params), sort_keys=True).encode()).hexdigest()[:12]


def _basis(cfg: dict[str, Any]) -> str:
    """Fingerprint of everything besides params that shapes a result."""
    return _digest({"costs": [asdict(CostModel.from_config(cfg, ledger)) for ledger in LEDGERS],
                    "size": (cfg.get("arena") or {}).get("start_sol", 0.5)})


class LiveFeed:
    """Read-only observations. On-chain reads are paced against a daily RPC call cap."""

    META_TTL_SEC = 60.0
    FALLBACK_CALLS = 12  # Charged when a failed subprocess cannot report its own usage.

    def __init__(self, usage: dict[str, Any] | None = None, inspect: Callable | None = None,
                 get_pool: Callable | None = None):
        self.usage = usage if usage is not None else {}
        self._inspect = inspect or (lambda pool: node_bridge.inspect_active_bin(pool, radius=5))
        self._get_pool = get_pool or api.get_pool
        self._meta: dict[str, tuple[float, dict[str, Any]]] = {}
        self._last_chain: dict[str, Observation] = {}
        self.error: str | None = None

    def _budget(self, now: float, cap: int, urgent: bool) -> bool:
        day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
        if self.usage.get("day") != day:
            self.usage.update(day=day, calls=0)
        self.usage["cap"] = cap
        if self.usage["calls"] + self.FALLBACK_CALLS > cap:
            return False
        # Routine reads spend evenly over the day. Landings may borrow from the rest of it.
        elapsed = (now % 86400) / 86400
        return urgent or self.usage["calls"] < cap * min(1.0, elapsed + 0.05)

    def _pool_meta(self, pool: str, now: float) -> dict[str, Any]:
        cached = self._meta.get(pool)
        if cached and now - cached[0] < self.META_TTL_SEC:
            return cached[1]
        raw = self._get_pool(pool)
        self._meta[pool] = (now, raw)
        return raw

    def observe(self, info: dict[str, Any], *, now: float, cap: int, urgent: bool = False,
                max_age: float = 120.0) -> Observation | None:
        pool, started = info["pool"], time.monotonic()
        try:
            meta = self._pool_meta(pool, now)
        except RuntimeError:
            meta = {}
        config = meta.get("pool_config") or {}
        sol_usd = finite((meta.get("token_x" if info["sol_is_x"] else "token_y") or {}).get("price"))
        volume = finite((meta.get("volume") or {}).get("30m"))
        volume_sol = volume / sol_usd if volume is not None and sol_usd else None
        if self._budget(now, cap, urgent):
            chain = self._inspect(pool)
            used = (chain.get("rpc") or {}).get("calls") if isinstance(chain, dict) else None
            self.usage["calls"] += used if isinstance(used, int) and used >= 0 else self.FALLBACK_CALLS
            obs = observation_from_chain(
                chain, pool=pool, token_mint=info["token_mint"], bin_step_bps=info["bin_step_bps"],
                now=now + time.monotonic() - started, fee_mode=config.get("collect_fee_mode"), tax_pct=info.get("tax_pct"),
                volume_30m_sol=volume_sol)
            if obs:
                self.error = None
                self._last_chain[pool] = obs
                return obs
            self.error = "On-chain depth read failed. Check the executor install and SOLANA_RPC_URL."
        else:
            self.error = "Daily RPC budget is pacing on-chain reads. Using price-only observations."
        return self._price_only(info, now + time.monotonic() - started, max_age)

    def _price_only(self, info: dict[str, Any], now: float, max_age: float) -> Observation | None:
        """Price from Meteora's API, located against the last on-chain anchor. Never carries depth."""
        anchor = self._last_chain.get(info["pool"])
        if not anchor:
            return None
        try:
            raw = self._get_pool(info["pool"])
        except RuntimeError:
            return None
        price = quote_price_sol(raw.get("current_price"), info["sol_is_x"])
        if price is None:
            return None
        fresh = now - anchor.ts <= max_age
        return Observation(
            ts=now, pool=anchor.pool, token_mint=anchor.token_mint, price=price, bin_step_bps=anchor.bin_step_bps,
            active_bin=bin_from_anchor(price, anchor.price, anchor.active_bin, anchor.bin_step_bps),
            sol_is_x=anchor.sol_is_x, fee_mode=anchor.fee_mode, tax_pct=anchor.tax_pct,
            base_fee_pct=anchor.base_fee_pct if fresh else None,
            effective_fee_pct=anchor.effective_fee_pct if fresh else None,
            protocol_fee_pct=anchor.protocol_fee_pct if fresh else None)


class PaperArena:
    def __init__(self, data_dir: Path, journal: JournalStore, feed: LiveFeed | None = None):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / "paper_arena.json"
        self.journal = journal
        self.lock_store = StrategyLock(self.data_dir)
        self._lock = threading.RLock()       # Short state changes only. Never held during I/O to a network.
        self._tick_lock = threading.Lock()   # One tick at a time.
        self.presets: dict[str, dict[str, Any]] = {}
        self.cycles: list[PaperCycle] = []
        self.last_closed: dict[str, float] = {}
        self.pools: dict[str, dict[str, Any]] = {}
        self.usage: dict[str, Any] = {}
        self.error: str | None = None
        self.note = ""
        self._latest: dict[str, Observation] = {}
        self._bars: dict[str, dict[str, Any]] = {}
        self._scanned: dict[str, int] = {}
        self._load()
        self.feed = feed or LiveFeed(self.usage)
        self.feed.usage = self.usage
        self._snapshot: dict[str, Any] = {}

    # ---- persistence ---------------------------------------------------
    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.presets = data["presets"]
            self.cycles = [PaperCycle.from_dict(c) for c in data["cycles"]]
            self.last_closed, self.pools, self.usage = data["last_closed"], data["pools"], data["usage"]
            self._bars = data.get("bars") if isinstance(data.get("bars"), dict) else {}
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError):
            # Paper state must not stop live stop-loss polling. Keep the file and refuse to run.
            self.presets, self.cycles, self.last_closed, self.pools, self.usage, self._bars = {}, [], {}, {}, {}, {}
            self.error = "paper_arena.json is unreadable. Move it away to restart the arena."
            return
        # A crash between the journal write and this file must not record a cycle twice.
        done = {(r["cycle_id"], r["ledger"]) for r in self.journal.arena_cycles()}
        self.cycles = [c for c in self.cycles if (c.cycle_id, c.ledger) not in done]

    def _save(self) -> None:
        atomic_write_text(self.path, json.dumps({
            "schema": 1, "presets": self.presets, "cycles": [c.to_dict() for c in self.cycles],
            "last_closed": self.last_closed, "pools": self.pools, "usage": self.usage,
            "bars": self._bars}, allow_nan=False))

    # ---- presets -------------------------------------------------------
    def sync_presets(self, cfg: dict[str, Any]) -> None:
        """Any change of params, cost assumptions or size starts a new version with zero cycles."""
        with self._lock:
            basis = _basis(cfg)
            for pid, spec in built_in_presets(cfg).items():
                saved = self.presets.get(pid)
                custom = bool(saved and saved.get("custom"))
                name, params = (saved["name"], saved["params"]) if custom else (spec["name"], spec["params"])
                if not saved or saved["basis"] != basis or _digest(saved["params"]) != _digest(params):
                    self._set_preset(pid, name, params, custom, basis)

    def _set_preset(self, pid: str, name: str, params: dict[str, Any], custom: bool, basis: str) -> None:
        version = (self.presets.get(pid) or {}).get("version", 0) + 1
        self.presets[pid] = {"id": pid, "name": name, "version": version, "strategy_id": f"{pid}v{version}",
                             "params": params, "custom": custom, "basis": basis, "since": time.time()}

    def edit_control(self, patch: dict[str, Any] | None, cfg: dict[str, Any], name: str = "") -> dict[str, Any]:
        """Customize preset D, or return it to the current config when `patch` is None."""
        with self._lock:
            self._refuse_if_broken()
            self.sync_presets(cfg)
            if patch is None:
                self._set_preset("D", "Control", control_params(cfg), False, _basis(cfg))
            else:
                params = clean_params(patch, self.presets["D"]["params"])
                if _digest(params) == _digest(self.presets["D"]["params"]):
                    raise ValueError("No change: the preset keeps its version and history")
                self._set_preset("D", (name.strip() or "Custom")[:40], params, True, _basis(cfg))
            self._save()
            self.publish(cfg)
            return self.presets["D"]

    def _refuse_if_broken(self) -> None:
        if self.error:
            raise ValueError(self.error)

    # ---- trading loop --------------------------------------------------
    def _record_bar(self, obs: Observation) -> None:
        price = finite(obs.price)
        if price is None or price <= 0:
            return
        rec = self._bars.setdefault(obs.pool, {"bars": [], "open": None})
        rec["open"], closed = update_ohlc_bar(rec.get("open"), obs.ts, price, INDICATOR_BAR_SEC)
        if closed is not None:
            rec["bars"] = [*rec.get("bars", []), list(closed)][-MAX_BARS:]
        rec["updated_at"] = obs.ts

    def _prune_bars(self, now: float) -> None:
        keep = {p: b for p, b in self._bars.items()
                if p in self.pools or now - (finite(b.get("updated_at")) or 0.0) < LOST_POOL_SEC}
        if len(keep) > MAX_BAR_POOLS:
            ordered = sorted(
                keep.items(),
                key=lambda item: (item[0] in self.pools, finite(item[1].get("updated_at")) or 0.0),
                reverse=True,
            )
            keep = dict(ordered[:MAX_BAR_POOLS])
        self._bars = keep

    def _pool_indicators(self, pool: str, params: dict[str, Any]) -> dict[str, Any]:
        """Causal EMA trend & Wilder-ATR SuperTrend state for `pool` from observed closed OHLC bars."""
        min_trend = finite(params.get("min_trend_pct"))
        st_mult = finite(params.get("supertrend_mult"))
        want_trend = min_trend is not None and min_trend > TREND_GATE_OFF
        want_st = st_mult is not None and st_mult > 0.0
        if not (want_trend or want_st):
            return {"enabled": False, "ema_fast": None, "ema_slow": None, "trend_samples": 0,
                    "ema_trend_pct": None, "st_state": None, "supertrend_bull": None, "ind_bar": None}
        rec = self._bars.get(pool) or {}
        ema_fast = ema_slow = None
        trend_samples = 0
        st_state = None
        for bar in rec.get("bars") or ():
            if len(bar) != 3:
                continue
            high, low, close = float(bar[0]), float(bar[1]), float(bar[2])
            if want_trend:
                ema_fast = ema_step(ema_fast, close, TREND_EMA_FAST_BARS)
                ema_slow = ema_step(ema_slow, close, TREND_EMA_SLOW_BARS)
                trend_samples += 1
            if want_st:
                st_state = supertrend_step(st_state, high, low, close, period=SUPERTREND_PERIOD, mult=st_mult)
        trend_pct = dual_ema_trend_pct(ema_fast, ema_slow) if trend_samples >= TREND_EMA_FAST_BARS else None
        st_bull = (st_state["dir"] == "BULL") if (st_state and st_state["count"] >= SUPERTREND_PERIOD) else None
        open_bar = rec.get("open")
        return {
            "enabled": True, "ema_fast": ema_fast, "ema_slow": ema_slow, "trend_samples": trend_samples,
            "ema_trend_pct": trend_pct, "st_state": dict(st_state) if st_state else None,
            "supertrend_bull": st_bull, "ind_bar": dict(open_bar) if isinstance(open_bar, dict) else None,
        }

    def _choose_pools(self, rows: list[dict[str, Any]], arena: dict[str, Any], now: float, enabled: bool) -> None:
        busy = {c.pool for c in self.cycles}
        self.pools = {p: info for p, info in self.pools.items() if p in busy}
        if not enabled:
            return
        mints = {info["token_mint"] for info in self.pools.values()}
        cooldown = float(arena.get("reentry_cooldown_min", 60)) * 60
        for row in rows:
            if len(self.pools) >= int(arena.get("max_pools", 4)):
                break
            if (row["pool"] in self.pools or row["token_mint"] in mints or not eligible(row)
                    or not any(self._can_enter(p, ledger, row, now, cooldown, check_indicators=False)
                               for p in self.presets.values() for ledger in LEDGERS)):
                continue
            mints.add(row["token_mint"])
            self.pools[row["pool"]] = {k: row[k] for k in ("pool", "symbol", "token_mint", "bin_step_bps", "sol_is_x",
                                                          "tax_pct")}

    def _can_enter(self, preset, ledger, row, now, cooldown, *, check_indicators: bool = True,
                   indicators: dict[str, Any] | None = None) -> bool:
        sid = preset["strategy_id"]
        if any(c.strategy_id == sid and c.ledger == ledger and c.token_mint == row["token_mint"] for c in self.cycles):
            return False
        if now - self.last_closed.get(f"{sid}:{ledger}:{row['token_mint']}", 0) < cooldown:
            return False
        params = preset["params"]
        if not check_indicators:
            params = {k: v for k, v in params.items() if k not in ("min_trend_pct", "supertrend_mult")}
            return not entry_blocks(params, row)
        if indicators is None:
            indicators = self._pool_indicators(row["pool"], params)
        if indicators["enabled"]:
            row = {**row, "ema_trend_pct": indicators["ema_trend_pct"],
                   "supertrend_bull": indicators["supertrend_bull"]}
        return not entry_blocks(params, row)

    def tick(self, rows: list[dict[str, Any]], cfg: dict[str, Any], *, source: str, scan_age: float,
             now: float | None = None) -> None:
        """One pass. `rows` are screener rows, used only while they are fresh live data."""
        if self.error or os.environ.get("FARMER_OFFLINE") == "1":
            return
        with self._tick_lock:
            arena = cfg.get("arena") or {}
            now, started = time.time() if now is None else now, time.monotonic()
            enabled = arena.get("enabled") is True
            max_age = float((cfg.get("microstructure") or {}).get("max_age_sec", 120))
            fresh = source == "live-meteora" and scan_age <= max_age
            with self._lock:
                self.sync_presets(cfg)
                self._choose_pools(rows if fresh else [], arena, now, enabled)
                pools = list(self.pools.values())
                landing = {c.pool for c in self.cycles if c.pending_leg and now >= c.pending_leg["land_ts"]}
            by_pool = {r["pool"]: r for r in rows} if fresh else {}
            observed = {}
            for info in pools:
                obs = self.feed.observe(info, now=now + time.monotonic() - started,
                                        cap=int(arena.get("daily_rpc_call_cap", 50_000)),
                                        urgent=info["pool"] in landing, max_age=max_age)
                if obs:
                    observed[info["pool"]] = obs
            with self._lock:
                for pool, obs in observed.items():
                    self._latest[pool] = obs
                    self._record_bar(obs)
                    self._advance(obs)
                    row = by_pool.get(pool)
                    if enabled and row and obs.verified and eligible(row):
                        self._enter(obs, row, arena, cfg)
                self._expire(now)
                self._note(enabled, fresh, rows)
                if enabled or pools:
                    self._save()
                self.publish(cfg)

    def _note(self, enabled: bool, fresh: bool, rows: list[dict[str, Any]]) -> None:
        if not enabled:
            self.note = "Stopped. Open cycles still run to their own exit." if self.cycles else "Stopped"
        elif not fresh:
            self.note = "Waiting for a fresh live scan"
        elif not any(r.get("depth_verified") for r in rows):
            self.note = "Waiting for on-chain depth. Needs the executor's npm install and SOLANA_RPC_URL."
        elif not self.pools:
            self.note = "No pool passes the shared eligibility checks right now"
        else:
            self.note = f"Watching {len(self.pools)} pools"

    def _expire(self, now: float) -> None:
        for cycle in list(self.cycles):
            if now - (cycle.last_ts or cycle.opened_at) < LOST_POOL_SEC:
                continue
            if cycle.status == "OPEN":
                cycle.expire(now, CostModel(**cycle.costs))
                self._finish(cycle)
            self.cycles.remove(cycle)
        self._prune_bars(now)

    def _advance(self, obs: Observation) -> None:
        for cycle in [c for c in self.cycles if c.pool == obs.pool]:
            cycle.step(obs, CostModel(**cycle.costs))
            if cycle.status == "CLOSED":
                self._finish(cycle)
            if cycle.status not in OPEN_STATES:
                self.cycles.remove(cycle)

    def _enter(self, obs: Observation, row: dict[str, Any], arena: dict[str, Any], cfg: dict[str, Any]) -> None:
        cooldown = float(arena.get("reentry_cooldown_min", 60)) * 60
        for preset in self.presets.values():
            indicators = self._pool_indicators(obs.pool, preset["params"])
            cycle_id = uuid.uuid4().hex[:12]  # Shared by both ledgers when they enter together.
            for ledger in LEDGERS:
                if not self._can_enter(preset, ledger, row, obs.ts, cooldown, indicators=indicators):
                    continue
                costs = CostModel.from_config(cfg, ledger)
                seed = ({
                    "ema_fast": indicators["ema_fast"],
                    "ema_slow": indicators["ema_slow"],
                    "trend_samples": indicators["trend_samples"],
                    "st_state": dict(indicators["st_state"]) if indicators["st_state"] else None,
                    "ind_bar": dict(indicators["ind_bar"]) if indicators["ind_bar"] else None,
                } if indicators["enabled"] else {})
                cycle = PaperCycle(
                    cycle_id=cycle_id, strategy_id=preset["strategy_id"], ledger=ledger, pool=obs.pool,
                    symbol=row["symbol"], token_mint=obs.token_mint, size_sol=float(arena.get("start_sol", 0.5)),
                    params=dict(preset["params"]), opened_at=obs.ts, costs=asdict(costs),
                    entry={"decided_at": obs.ts, "effective_fee_pct": obs.effective_fee_pct,
                           "effective_ratio": row.get("effective_ratio"), "onchain_verified": obs.verified,
                           **wall_metrics(obs)},
                    **seed)
                cycle.schedule("OPEN", obs.ts, costs)
                self.cycles.append(cycle)

    def _finish(self, cycle: PaperCycle) -> None:
        row = closed_row(cycle, "arena")
        self._write_fills(cycle)
        self.journal.record(row)
        self.last_closed[f"{cycle.strategy_id}:{cycle.ledger}:{cycle.token_mint}"] = cycle.closed_at

    def _write_fills(self, cycle: PaperCycle) -> None:
        """Audit trail that `python3 -m farmer.core.backtester <file>` can replay."""
        folder = self.data_dir / "paper_fills"
        folder.mkdir(exist_ok=True)
        day = datetime.fromtimestamp(cycle.closed_at, timezone.utc).date().isoformat()
        with (folder / f"{day}.jsonl").open("a", encoding="utf-8") as stream:
            stream.writelines(json.dumps(f, allow_nan=False) + "\n" for f in cycle.fills)

    # ---- views ---------------------------------------------------------
    def _verdict(self, preset: dict[str, Any], rows: list[dict[str, Any]], cfg: dict[str, Any]) -> dict[str, Any]:
        arena, sid = cfg.get("arena") or {}, preset["strategy_id"]
        bankroll = float(arena.get("start_sol", 0.5)) * int(arena.get("max_pools", 4))
        ledgers, marks = {}, {}
        for ledger in LEDGERS:
            marks[ledger] = [c.exit_value(CostModel(**c.costs), self._latest.get(c.pool)) for c in self.cycles
                             if c.strategy_id == sid and c.ledger == ledger]
            mine = [r for r in rows if r.get("strategy_id") == sid and r.get("ledger") == ledger]
            ledgers[ledger] = metrics(mine, bankroll)
            ledgers[ledger]["open_cycles"] = len(marks[ledger])
            if ledger == "1.0":
                verdict = graduate(mine, bankroll_sol=bankroll, open_marks=marks[ledger], skip=self._scanned.get(sid, 0))
                self._scanned[sid] = verdict["scanned"]
        verdict["stress"] = stress_badge(ledgers["1.5"])
        return {"verdict": verdict, "ledgers": ledgers}

    def publish(self, cfg: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if not self.error:
                self.sync_presets(cfg)
            rows = self.journal.arena_cycles()
            presets = [{**p, **self._verdict(p, rows, cfg)} for _, p in sorted(self.presets.items())]
            self._snapshot = {
                "enabled": (cfg.get("arena") or {}).get("enabled") is True and not self.error,
                "error": self.error, "note": self.note, "feed_error": self.feed.error,
                "rpc": {k: self.usage.get(k) for k in ("day", "calls", "cap")},
                "start_sol": (cfg.get("arena") or {}).get("start_sol", 0.5),
                "pools": [info["symbol"] for info in self.pools.values()],
                "presets": presets, "updated_at": time.time(),
                "open": [{"strategy_id": c.strategy_id, "ledger": c.ledger, "symbol": c.symbol, "pool": c.pool,
                          "status": c.status, "side": c.side, "opened_at": c.opened_at,
                          "bins": [b["id"] for b in c.bins], "rebalances": c.rebalances, "flags": c.flags}
                         for c in self.cycles],
                "recent": [{k: r.get(k) for k in ("strategy_id", "ledger", "symbol", "closed_at", "close_reason",
                                                  "true_net_pnl_sol", "gross_fee_sol", "flags", "rebalance_count")}
                           for r in reversed(rows[-20:])],
            }
            return self._snapshot

    def snapshot(self, cfg: dict[str, Any]) -> dict[str, Any]:
        """Last published view. The first call builds it."""
        return self._snapshot or self.publish(cfg)

    def lock_strategy(self, strategy_id: str, cfg: dict[str, Any], confirm: Any, override_reason: Any) -> dict[str, Any]:
        with self._lock:
            self._refuse_if_broken()
            self.publish(cfg)
            preset = next((p for p in self._snapshot["presets"] if p["strategy_id"] == strategy_id), None)
            if not preset:
                raise ValueError("That preset version is no longer current. Reload and review it again.")
            proof = {"verdict": preset["verdict"],
                     "ledgers": {k: {f: v for f, v in m.items() if f != "curve"} for k, m in preset["ledgers"].items()}}
            self._save()  # A restart must not hand this version number to different params.
            params = {**preset["params"], "start_sol": self._snapshot["start_sol"]}
            return self.lock_store.lock(strategy_id=strategy_id, name=preset["name"], params=params,
                                        verdict=preset["verdict"], proof=proof, confirm=confirm,
                                        override_reason=override_reason)


def eligible(row: dict[str, Any]) -> bool:
    """Checks shared by every preset. Unknown depth or transfer tax never passes."""
    return bool(row.get("depth_verified") and row.get("onchain_verified") and row.get("tax_verified")
                and row.get("asym_pass") and not row.get("hard_bans") and not row.get("sample"))


def closed_row(cycle: PaperCycle, kind: str) -> dict[str, Any]:
    """Journal row for a closed cycle, after rebuilding its PnL independently with `replay_tape`."""
    report = replay_tape(cycle.fills)
    replayed = report["cycles"][0]["net_sol"] if len(report["cycles"]) == 1 else None
    if replayed is None or abs(replayed - cycle.net_sol) > REPLAY_TOLERANCE_SOL:
        cycle.flag("replay_mismatch")
    return {
        "kind": kind, "dry_run": True, "strategy_id": cycle.strategy_id, "ledger": cycle.ledger,
        "cycle_id": cycle.cycle_id, "symbol": cycle.symbol, "pool": cycle.pool, "token_mint": cycle.token_mint,
        "opened_at": cycle.opened_at, "closed_at": cycle.closed_at, "initial_sol": cycle.initial_sol,
        "entry": cycle.entry, "close_reason": cycle.close_reason, "rebalance_count": cycle.rebalances,
        "flags": cycle.flags, "unscored_chatter_sol": cycle.unscored_chatter_sol,
        "route_fee_sol": cycle.route_fee_sol, "pnl_sol": cycle.net_sol,
        "replay_net_sol": replayed, "fills": len(cycle.fills), **cycle.waterfall()}

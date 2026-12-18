"""Zero-Swap 1-Bin Auto-Compound Farmer Engine.

Core lifecycle matching the proven single-sided ping-pong model:
  - Open: 100% SOL in [activeBinId - bins, activeBinId - 1] (BID_SOL)
  - Price drops through bin -> position becomes 100% Token + accrued fees.
    After anti-whipsaw confirmation (`rebalance_delay_sec` and `min_oos_bins`),
    close+claim and re-open 100% Token + Token fees in [activeBinId + 1, activeBinId + bins] (ASK_TOKEN).
    ZERO SWAP! Accrued SOL fees remain queued (`pending_sol`) until next BID flip.
  - Price rises through bin -> position becomes 100% SOL + accrued fees.
    Close+claim and re-open 100% SOL + SOL fees + `pending_sol` + `pending_topup_sol`
    in [activeBinId - bins, activeBinId - 1] (BID_SOL). ZERO SWAP!
  - Close: close+claim (+ optional Jupiter swap Token -> SOL) and write to Journal.
  - Supports full Paper / Dry-Run simulation AND Live Meteora SDK execution.
"""
from __future__ import annotations

import json
import math
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import journal, node_bridge, notify
from .math1bin import compute_range_pct, evaluate_limits


@dataclass
class FarmerTask:
    task_id: str
    pool: str
    symbol: str
    token_mint: str
    bin_step_bps: int
    base_fee_pct: float
    bins: int = 1
    initial_sol: float = 0.5
    dry_run: bool = True

    # Lifecycle: RUNNING | STOPPED | CLOSED
    status: str = "RUNNING"
    # Side: BID_SOL (SOL below price) | ASK_TOKEN (Token above price)
    side: str = "BID_SOL"
    position_pubkey: str | None = None

    # Bin & price tracking
    active_bin_id: int = 0
    lower_bin_id: int = -1
    upper_bin_id: int = -1
    entry_price: float = 1.0
    current_price: float = 1.0
    token_delta_pct: float = 0.0

    # Dual-side compounding ledger
    principal_sol: float = 0.5
    principal_tok: float = 0.0
    pending_sol: float = 0.0
    pending_tok: float = 0.0
    pending_topup_sol: float = 0.0
    fees_earned_sol: float = 0.0
    tx_costs_sol: float = 0.0
    liquidity_sol_eq: float = 0.5
    pnl_sol: float = 0.0
    pnl_pct: float = 0.0
    peak_pnl_pct: float = 0.0

    # Rebalance & anti-whipsaw state
    rebalance_count: int = 0
    consecutive_down_flips: int = 0
    oor_since_ts: float | None = None
    rebalance_delay_sec: int = 6
    min_oos_bins: int = 1
    max_consecutive_down_flips: int = 5
    max_hold_hours: float | None = 4.0

    # Limits
    take_profit_pct: float | None = 20.0
    stop_loss_pct: float | None = -10.0
    trailing_stop_trigger_pct: float | None = 10.0
    trailing_stop_drop_pct: float | None = 5.0

    # Metadata & recent events
    created_at: int = field(default_factory=lambda: int(time.time()))
    updated_at: int = field(default_factory=lambda: int(time.time()))
    closed_at: int | None = None
    close_reason: str = ""
    last_error: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)

    def add_event(self, kind: str, msg: str) -> None:
        self.events.insert(0, {"ts": int(time.time()), "kind": kind, "msg": msg})
        self.events = self.events[:25]

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["range_pct"] = compute_range_pct(self.bins, self.bin_step_bps)
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FarmerTask":
        allowed = {f for f in cls.__dataclass_fields__}
        clean = {k: v for k, v in data.items() if k in allowed}
        return cls(**clean)


class FarmerEngine:
    def __init__(self, data_dir: Path, journal_store: journal.JournalStore):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.data_dir / "farmer_tasks.json"
        self.journal = journal_store
        self._lock = threading.RLock()
        self.tasks: dict[str, FarmerTask] = {}
        self._spawn_history: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
            for item in payload.get("tasks", []):
                t = FarmerTask.from_dict(item)
                self.tasks[t.task_id] = t
            self._spawn_history = list(payload.get("spawn_history", []))
        except Exception:
            pass

    def _save(self) -> None:
        payload = {
            "tasks": [t.to_dict() for t in self.tasks.values()],
            "spawn_history": self._spawn_history[-200:],
        }
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)

    def list_tasks(self, include_closed: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                t.to_dict()
                for t in sorted(self.tasks.values(), key=lambda x: x.created_at, reverse=True)
                if include_closed or t.status != "CLOSED"
            ]
            return rows

    def get_task(self, task_id: str) -> FarmerTask | None:
        with self._lock:
            return self.tasks.get(task_id)

    def can_auto_spawn(self, pool: str, token_mint: str, cfg: dict[str, Any]) -> tuple[bool, str]:
        acfg = cfg.get("auto_spawn") or {}
        if not acfg.get("enabled", False):
            return False, "auto_spawn disabled"
        now = time.time()
        max_per_day = int(acfg.get("max_tasks_per_day") or 3)
        recent_24h = [s for s in self._spawn_history if now - float(s.get("ts") or 0) < 86400]
        if len(recent_24h) >= max_per_day:
            return False, f"max {max_per_day} tasks/day reached"
        if acfg.get("one_coin_one_task", True):
            for t in self.tasks.values():
                if t.status != "CLOSED" and (t.pool == pool or (token_mint and t.token_mint == token_mint)):
                    return False, "active task already exists for coin"
        cooldown_h = float(acfg.get("reentry_cooldown_hours") or 24)
        for s in self._spawn_history:
            if s.get("pool") == pool and (now - float(s.get("ts") or 0)) < cooldown_h * 3600:
                return False, f"re-entry cooldown ({cooldown_h:.0f}h)"
        return True, "ok"

    def create_task(
        self,
        *,
        pool: str,
        symbol: str,
        token_mint: str,
        bin_step_bps: int,
        base_fee_pct: float,
        bins: int = 1,
        start_sol: float = 0.5,
        dry_run: bool = True,
        entry_price: float = 1.0,
        active_bin_id: int = 0,
        limits: dict[str, Any] | None = None,
        rebalance_delay_sec: int = 8,
        min_oos_bins: int = 1,
        max_consecutive_down_flips: int = 6,
        cfg: dict[str, Any] | None = None,
    ) -> FarmerTask:
        if start_sol < 0.01:
            raise ValueError("Start liquidity must be >= 0.01 SOL")
        n_bins = max(1, min(15, int(bins)))
        lim = limits or {}
        tid = uuid.uuid4().hex[:8]
        price = entry_price if entry_price > 0 else 1.0

        task = FarmerTask(
            task_id=tid,
            pool=pool,
            symbol=symbol.upper(),
            token_mint=token_mint,
            bin_step_bps=max(1, int(bin_step_bps)),
            base_fee_pct=max(0.01, float(base_fee_pct)),
            bins=n_bins,
            initial_sol=round(float(start_sol), 6),
            dry_run=bool(dry_run),
            status="RUNNING",
            side="BID_SOL",
            active_bin_id=int(active_bin_id),
            lower_bin_id=int(active_bin_id) - n_bins,
            upper_bin_id=int(active_bin_id) - 1,
            entry_price=price,
            current_price=price,
            principal_sol=round(float(start_sol), 6),
            liquidity_sol_eq=round(float(start_sol), 6),
            rebalance_delay_sec=max(0, int(rebalance_delay_sec)),
            min_oos_bins=max(1, int(min_oos_bins)),
            max_consecutive_down_flips=max(1, int(max_consecutive_down_flips)),
            take_profit_pct=lim.get("take_profit_pct"),
            stop_loss_pct=lim.get("stop_loss_pct"),
            trailing_stop_trigger_pct=lim.get("trailing_stop_trigger_pct"),
            trailing_stop_drop_pct=lim.get("trailing_stop_drop_pct"),
        )

        if not task.dry_run:
            fcfg = (cfg or {}).get("farmer") or {}
            res = node_bridge.run_executor(
                [
                    "--action",
                    "open_bid",
                    "--pool",
                    pool,
                    "--sol",
                    str(start_sol),
                    "--bins",
                    str(n_bins),
                    "--slippage",
                    str(fcfg.get("meteora_slippage_pct", 0.0)),
                    "--priority",
                    str(fcfg.get("meteora_priority_fee_sol", 0.00001)),
                ]
            )
            if not res.get("ok"):
                raise RuntimeError(res.get("error") or "Failed to open live 1-bin position")
            task.position_pubkey = res.get("position")
            task.active_bin_id = int(res.get("activeBinId") or active_bin_id)
            task.lower_bin_id = int(res.get("minBinId") or (task.active_bin_id - n_bins))
            task.upper_bin_id = int(res.get("maxBinId") or (task.active_bin_id - 1))
            if res.get("activePrice"):
                task.entry_price = float(res["activePrice"])
                task.current_price = task.entry_price
            task.tx_costs_sol += float(res.get("feeLamports") or 15000) / 1e9
            task.add_event("OPEN", f"Live BID opened {n_bins} bin(s) [{task.lower_bin_id}..{task.upper_bin_id}]")
        else:
            task.position_pubkey = f"PAPER-{tid}"
            task.tx_costs_sol = 0.00002
            task.add_event("OPEN", f"Dry-Run BID opened {n_bins} bin(s) with {start_sol:.3f} SOL")

        with self._lock:
            self.tasks[tid] = task
            self._spawn_history.append({"ts": int(time.time()), "pool": pool, "task_id": tid})
            self._save()

        notify.send_telegram(
            f"<b>Farmer Started</b> {'[DRY-RUN]' if task.dry_run else '[LIVE]'}\n"
            f"{task.symbol}/SOL · {task.bins} bin(s) · {task.initial_sol:.3f} SOL"
        )
        return task

    def pause_task(self, task_id: str) -> FarmerTask:
        with self._lock:
            task = self.tasks.get(task_id)
            if not task or task.status == "CLOSED":
                raise KeyError("Active task not found")
            task.status = "STOPPED"
            task.oor_since_ts = None
            task.updated_at = int(time.time())
            task.add_event("STOP", "Rebalancing paused")
            self._save()
            return task

    def resume_task(self, task_id: str) -> FarmerTask:
        with self._lock:
            task = self.tasks.get(task_id)
            if not task or task.status == "CLOSED":
                raise KeyError("Task not found")
            task.status = "RUNNING"
            task.updated_at = int(time.time())
            task.add_event("START", "Rebalancing resumed")
            self._save()
            return task

    def update_limits(self, task_id: str, limits: dict[str, Any]) -> FarmerTask:
        with self._lock:
            task = self.tasks.get(task_id)
            if not task or task.status == "CLOSED":
                raise KeyError("Active task not found")
            for k in ("take_profit_pct", "stop_loss_pct", "trailing_stop_trigger_pct", "trailing_stop_drop_pct"):
                if k in limits:
                    v = limits[k]
                    setattr(task, k, None if v in (None, "") else float(v))
            task.updated_at = int(time.time())
            task.add_event("LIMITS", "Updated TP/SL/TSL limits")
            self._save()
            return task

    def topup_sol(self, task_id: str, amount_sol: float) -> FarmerTask:
        if amount_sol < 0.01:
            raise ValueError("Top-up must be >= 0.01 SOL")
        with self._lock:
            task = self.tasks.get(task_id)
            if not task or task.status == "CLOSED":
                raise KeyError("Active task not found")
            task.initial_sol = round(task.initial_sol + amount_sol, 6)
            if task.side == "BID_SOL":
                task.principal_sol = round(task.principal_sol + amount_sol, 6)
                task.liquidity_sol_eq = round(task.liquidity_sol_eq + amount_sol, 6)
                task.add_event("TOPUP", f"+{amount_sol:.3f} SOL added directly to BID position")
            else:
                task.pending_topup_sol = round(task.pending_topup_sol + amount_sol, 6)
                task.add_event("TOPUP", f"+{amount_sol:.3f} SOL queued for next BID rebalance")
            task.updated_at = int(time.time())
            self._recompute_pnl(task)
            self._save()
            return task

    def _recompute_pnl(self, task: FarmerTask) -> None:
        liq = (
            task.principal_sol
            + (task.principal_tok * task.current_price)
            + task.pending_sol
            + (task.pending_tok * task.current_price)
            + task.pending_topup_sol
        )
        task.liquidity_sol_eq = round(max(0.0, liq), 6)
        task.pnl_sol = round(task.liquidity_sol_eq - task.initial_sol - task.tx_costs_sol, 6)
        task.pnl_pct = round((task.pnl_sol / task.initial_sol) * 100.0, 2) if task.initial_sol > 0 else 0.0
        if task.pnl_pct > task.peak_pnl_pct:
            task.peak_pnl_pct = task.pnl_pct
        if task.entry_price > 0:
            task.token_delta_pct = round(((task.current_price - task.entry_price) / task.entry_price) * 100.0, 2)

    def step_task(
        self,
        task_id: str,
        *,
        new_active_bin_id: int,
        new_price: float,
        now_ts: float | None = None,
        cfg: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Advance one task by one price/bin observation. Handles zero-swap ping-pong,
        dual-side fee stacking, anti-whipsaw confirmation, and TP/SL/TSL auto-close."""
        now = time.time() if now_ts is None else float(now_ts)
        with self._lock:
            task = self.tasks.get(task_id)
            if not task or task.status == "CLOSED":
                return {"action": "none"}

            prev_bin = task.active_bin_id
            task.active_bin_id = int(new_active_bin_id)
            if new_price > 0:
                task.current_price = float(new_price)
            task.updated_at = int(now)

            # In Dry-Run mode, simulate fee accrual & conversion when price traverses the bin range
            if task.dry_run:
                self._simulate_bin_fill(task, prev_bin, int(new_active_bin_id))

            self._recompute_pnl(task)

            # 1) Always check TP / SL / TSL limits even when paused? Only while RUNNING.
            if task.status != "RUNNING":
                self._save()
                return {"action": "paused", "task": task.to_dict()}

            should_close, reason = evaluate_limits(
                pnl_pct=task.pnl_pct,
                peak_pnl_pct=task.peak_pnl_pct,
                take_profit_pct=task.take_profit_pct,
                stop_loss_pct=task.stop_loss_pct,
                trailing_stop_trigger_pct=task.trailing_stop_trigger_pct,
                trailing_stop_drop_pct=task.trailing_stop_drop_pct,
            )
            if should_close:
                closed = self.close_task(task_id, reason=reason, cfg=cfg)
                return {"action": "closed", "reason": reason, "task": closed.to_dict()}

            # Anti-overhold exit (prevents 29h SKYNET-style giveback after hype fades)
            if task.max_hold_hours is not None and task.max_hold_hours > 0:
                held_h = (now - task.created_at) / 3600.0
                if held_h >= task.max_hold_hours:
                    reason = f"Max hold reached ({held_h:.1f}h >= {task.max_hold_hours:.1f}h)"
                    closed = self.close_task(task_id, reason=reason, cfg=cfg)
                    return {"action": "closed", "reason": reason, "task": closed.to_dict()}

            # 2) Check OOR condition for zero-swap ping-pong rebalance
            oor_dir = self._detect_oor(task)
            if oor_dir is None:
                task.oor_since_ts = None
                self._save()
                return {"action": "hold", "task": task.to_dict()}

            if task.oor_since_ts is None:
                task.oor_since_ts = now
                if task.rebalance_delay_sec > 0:
                    self._save()
                    return {"action": "oor_waiting", "task": task.to_dict()}

            if (now - task.oor_since_ts) < task.rebalance_delay_sec:
                self._save()
                return {"action": "oor_waiting", "task": task.to_dict()}

            # Confirmed OOR -> execute zero-swap rebalance!
            action_taken = self._execute_rebalance(task, oor_dir, cfg=cfg)
            self._recompute_pnl(task)

            # Anti-freefall circuit breaker
            if task.consecutive_down_flips >= task.max_consecutive_down_flips:
                reason = f"Anti-freefall cut ({task.consecutive_down_flips} consecutive down flips)"
                closed = self.close_task(task_id, reason=reason, cfg=cfg)
                return {"action": "closed", "reason": reason, "task": closed.to_dict()}

            self._save()
            return {"action": action_taken, "task": task.to_dict()}

    def _detect_oor(self, task: FarmerTask) -> str | None:
        """Return target rebalance direction when active bin has crossed past our range."""
        min_shift = max(1, task.min_oos_bins)
        if task.side == "BID_SOL":
            # Price dropped below our SOL bid bin -> we now hold 100% Token -> flip to ASK_TOKEN
            if task.active_bin_id <= task.lower_bin_id - (min_shift - 1):
                return "TO_ASK"
            # Price ran away upward (above active bin + min_shift) -> chase upward with SOL (re-center BID)
            if task.active_bin_id >= task.upper_bin_id + 1 + min_shift:
                return "RECENTER_BID"
        else:
            # ASK_TOKEN: Price rose above our Token ask bin -> we now hold 100% SOL -> flip to BID_SOL
            if task.active_bin_id >= task.upper_bin_id + (min_shift - 1):
                return "TO_BID"
            # Price dropped away downward -> chase downward with Token (re-center ASK)
            if task.active_bin_id <= task.lower_bin_id - 1 - min_shift:
                return "RECENTER_ASK"
        return None

    def _simulate_bin_fill(self, task: FarmerTask, prev_bin: int, new_bin: int) -> None:
        """Deterministic paper-trade simulation of single-bin fill & fee capture."""
        fee_rate = task.base_fee_pct / 100.0
        if task.side == "BID_SOL":
            # Price crossed down through our BID bins -> SOL converts to Token + earns fee
            if new_bin <= task.lower_bin_id and task.principal_sol > 0:
                avg_fill_price = task.current_price * (1.0 + (task.bin_step_bps * task.bins) / 20_000.0)
                fee_sol = task.principal_sol * fee_rate
                task.fees_earned_sol = round(task.fees_earned_sol + fee_sol, 6)
                task.pending_sol = round(task.pending_sol + fee_sol, 6)
                task.principal_tok = round(task.principal_tok + (task.principal_sol / max(avg_fill_price, 1e-12)), 8)
                task.principal_sol = 0.0
            elif prev_bin != new_bin and task.lower_bin_id <= new_bin <= task.upper_bin_id:
                # Partial ping-pong inside bin earns half-fill fee
                fee_sol = task.principal_sol * fee_rate * 0.45
                task.fees_earned_sol = round(task.fees_earned_sol + fee_sol, 6)
                task.pending_sol = round(task.pending_sol + fee_sol, 6)
        else:
            # ASK_TOKEN: Price crossed up through our ASK bins -> Token converts back to SOL + earns fee
            if new_bin >= task.upper_bin_id and task.principal_tok > 0:
                avg_fill_price = task.current_price / (1.0 + (task.bin_step_bps * task.bins) / 20_000.0)
                sol_out = task.principal_tok * avg_fill_price
                fee_sol = sol_out * fee_rate
                task.fees_earned_sol = round(task.fees_earned_sol + fee_sol, 6)
                task.principal_sol = round(task.principal_sol + sol_out + fee_sol, 6)
                task.principal_tok = 0.0

    def _execute_rebalance(self, task: FarmerTask, direction: str, cfg: dict[str, Any] | None = None) -> str:
        fcfg = (cfg or {}).get("farmer") or {}
        task.oor_since_ts = None
        n = task.bins

        if direction in ("TO_ASK", "RECENTER_ASK"):
            if direction == "TO_ASK":
                task.consecutive_down_flips += 1
            if not task.dry_run:
                res = node_bridge.run_executor(
                    [
                        "--action",
                        "rebalance_to_ask",
                        "--pool",
                        task.pool,
                        "--position",
                        str(task.position_pubkey),
                        "--bins",
                        str(n),
                        "--slippage",
                        str(fcfg.get("meteora_slippage_pct", 0.0)),
                        "--priority",
                        str(fcfg.get("meteora_priority_fee_sol", 0.00001)),
                    ]
                )
                if not res.get("ok"):
                    task.last_error = str(res.get("error") or "rebalance_to_ask failed")
                    task.add_event("ERROR", task.last_error)
                    return "error"
                task.position_pubkey = res.get("position")
                task.lower_bin_id = int(res.get("minBinId") or (task.active_bin_id + 1))
                task.upper_bin_id = int(res.get("maxBinId") or (task.active_bin_id + n))
                task.tx_costs_sol += float(res.get("feeLamports") or 30000) / 1e9
            else:
                # Stack any pending token fees into principal_tok
                task.principal_tok = round(task.principal_tok + task.pending_tok, 8)
                task.pending_tok = 0.0
                task.lower_bin_id = task.active_bin_id + 1
                task.upper_bin_id = task.active_bin_id + n
                task.tx_costs_sol = round(task.tx_costs_sol + 0.00003, 6)

            task.side = "ASK_TOKEN"
            task.rebalance_count += 1
            task.last_error = ""
            task.add_event(
                "REBALANCE",
                f"Zero-swap -> ASK [{task.lower_bin_id}..{task.upper_bin_id}] (fees stacked, #{task.rebalance_count})",
            )
            return "rebalanced_to_ask"

        # TO_BID or RECENTER_BID -> stack principal_sol + pending_sol + pending_topup_sol!
        task.consecutive_down_flips = 0
        extra_sol = round(task.pending_sol + task.pending_topup_sol, 6)
        if not task.dry_run:
            res = node_bridge.run_executor(
                [
                    "--action",
                    "rebalance_to_bid",
                    "--pool",
                    task.pool,
                    "--position",
                    str(task.position_pubkey),
                    "--bins",
                    str(n),
                    "--extra-sol",
                    str(extra_sol),
                    "--slippage",
                    str(fcfg.get("meteora_slippage_pct", 0.0)),
                    "--priority",
                    str(fcfg.get("meteora_priority_fee_sol", 0.00001)),
                ]
            )
            if not res.get("ok"):
                task.last_error = str(res.get("error") or "rebalance_to_bid failed")
                task.add_event("ERROR", task.last_error)
                return "error"
            task.position_pubkey = res.get("position")
            task.lower_bin_id = int(res.get("minBinId") or (task.active_bin_id - n))
            task.upper_bin_id = int(res.get("maxBinId") or (task.active_bin_id - 1))
            task.tx_costs_sol += float(res.get("feeLamports") or 30000) / 1e9
            task.principal_sol = float(res.get("compoundedSol") or (task.principal_sol + extra_sol))
            task.pending_sol = 0.0
            task.pending_topup_sol = 0.0
        else:
            task.principal_sol = round(task.principal_sol + extra_sol, 6)
            task.pending_sol = 0.0
            task.pending_topup_sol = 0.0
            task.lower_bin_id = task.active_bin_id - n
            task.upper_bin_id = task.active_bin_id - 1
            task.tx_costs_sol = round(task.tx_costs_sol + 0.00003, 6)

        task.side = "BID_SOL"
        task.rebalance_count += 1
        task.last_error = ""
        task.add_event(
            "REBALANCE",
            f"Zero-swap -> BID [{task.lower_bin_id}..{task.upper_bin_id}] ({task.principal_sol:.4f} SOL stacked, #{task.rebalance_count})",
        )
        return "rebalanced_to_bid"

    def close_task(
        self,
        task_id: str,
        *,
        reason: str = "Manual close",
        sell_to_sol: bool | None = None,
        cfg: dict[str, Any] | None = None,
    ) -> FarmerTask:
        with self._lock:
            task = self.tasks.get(task_id)
            if not task:
                raise KeyError("Task not found")
            if task.status == "CLOSED":
                return task

            fcfg = (cfg or {}).get("farmer") or {}
            do_sell = fcfg.get("jupiter_sell_on_close", True) if sell_to_sol is None else bool(sell_to_sol)

            if not task.dry_run and task.position_pubkey:
                args = [
                    "--action",
                    "close_task",
                    "--pool",
                    task.pool,
                    "--position",
                    task.position_pubkey,
                    "--jupiter-slippage",
                    str(fcfg.get("jupiter_slippage_pct", 3.0)),
                    "--priority",
                    str(fcfg.get("jupiter_priority_fee_sol", 0.00001)),
                ]
                if do_sell:
                    args.append("--sell-to-sol")
                res = node_bridge.run_executor(args)
                if not res.get("ok"):
                    task.last_error = str(res.get("error") or "close_task failed")
                    task.add_event("ERROR", task.last_error)
                    self._save()
                    raise RuntimeError(task.last_error)
                task.tx_costs_sol += float(res.get("feeLamports") or 15000) / 1e9
            else:
                task.tx_costs_sol = round(task.tx_costs_sol + 0.00002, 6)

            self._recompute_pnl(task)
            now = int(time.time())
            task.status = "CLOSED"
            task.closed_at = now
            task.updated_at = now
            task.close_reason = reason
            task.add_event("CLOSE", f"Closed ({reason}) · Net PnL {task.pnl_sol:+.4f} SOL ({task.pnl_pct:+.2f}%)")
            self._save()

            self.journal.record(
                {
                    "task_id": task.task_id,
                    "symbol": task.symbol,
                    "pool": task.pool,
                    "bins": task.bins,
                    "dry_run": task.dry_run,
                    "initial_sol": task.initial_sol,
                    "final_sol": round(task.liquidity_sol_eq - task.tx_costs_sol, 6),
                    "fees_sol": task.fees_earned_sol,
                    "tx_costs_sol": task.tx_costs_sol,
                    "pnl_sol": task.pnl_sol,
                    "pnl_pct": task.pnl_pct,
                    "token_delta_pct": task.token_delta_pct,
                    "rebalance_count": task.rebalance_count,
                    "duration_sec": max(1, now - task.created_at),
                    "close_reason": reason,
                }
            )
            notify.send_telegram(
                f"<b>Farmer Closed</b> {'[DRY-RUN]' if task.dry_run else '[LIVE]'}\n"
                f"{task.symbol}/SOL · {reason}\n"
                f"PnL: <b>{task.pnl_sol:+.4f} SOL ({task.pnl_pct:+.2f}%)</b> | Fees: {task.fees_earned_sol:.4f} SOL"
            )
            return task

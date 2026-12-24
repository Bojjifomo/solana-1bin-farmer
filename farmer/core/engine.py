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
import os
from functools import wraps
import math
import queue
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import api, journal, node_bridge, notify
from .math1bin import compute_range_pct, evaluate_limits
from .paper_sim import CostModel, Observation, bin_from_anchor, crossing_fill, exit_quote, fee_asset
from .settings import clean_limits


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
    entry_bin_id: int = 0
    current_price: float = 1.0
    token_delta_pct: float = 0.0

    # Dual-side compounding ledger
    principal_sol: float = 0.5
    principal_tok: float = 0.0
    pending_sol: float = 0.0
    pending_tok: float = 0.0
    pending_token_raw: str = "0"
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

    rent_locked_sol: float = 0.0
    operation_id: str = ""
    reconciliation: list[dict[str, Any]] = field(default_factory=list)
    paper_markout_sol: float = 0.0
    crowding_bin: int | None = None
    initial_bin_share_pct: float | None = None
    current_bin_share_pct: float | None = None
    active_tvl_sol: float | None = None
    crowding_exit: bool = False
    crowding_slot: int = -1
    crowding_drop_pct: float | None = None  # Per-task exit from a locked strategy. None uses the global setting.
    strategy_id: str = ""

    # Paper-only realism fields
    sol_is_x: bool = False
    price_unit: str = ""      # "sol" once entry_price is anchored to an observed SOL quote
    simulated: bool = False   # Set by manual "Sim" steps. Never comparable with observed fills.
    exit_cost_sol: float = 0.0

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
        clean.setdefault("entry_bin_id", clean.get("active_bin_id", 0))
        return cls(**clean)


def _cause(action: str, res: Any, exc: Exception) -> str:
    """Why a live step stopped. Goes to the event log only, never into the decision to continue."""
    res = res if isinstance(res, dict) else {}
    said = res.get("cause") or res.get("error")
    return node_bridge.scrub(f"{action}: {type(exc).__name__}: {exc}" + (f" | executor: {said}" if said else ""), 400)


def serialized(fn):
    @wraps(fn)
    def call(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return call


class FarmerEngine:
    def __init__(self, data_dir: Path, journal_store: journal.JournalStore):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.data_dir / "farmer_tasks.json"
        self.journal = journal_store
        self._lock = threading.RLock()
        self.tasks: dict[str, FarmerTask] = {}
        self._spawn_history: list[dict[str, Any]] = []
        self._snapshot: list[dict[str, Any]] = []
        self._market: dict[str, Observation] = {}
        self._outbox: queue.Queue[str] = queue.Queue(maxsize=200)
        self._sender: threading.Thread | None = None
        self.on_live_call: Callable[[str, float, Any], None] | None = None  # Timing only. Must not raise.
        self._load()
        self._publish()

    def _load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
            for item in payload.get("tasks", []):
                t = FarmerTask.from_dict(item)
                if t.status == "requires_attention":
                    self._read_receipts(t)
                self.tasks[t.task_id] = t
            self._spawn_history = list(payload.get("spawn_history", []))
        except Exception as exc:
            raise RuntimeError("Task state unreadable, reconcile before startup") from exc

    def _publish(self, in_flight: FarmerTask | None = None, previous: str = "") -> None:
        """Replace the lock-free view. Readers only ever see a complete list."""
        rows = [t.to_dict() for t in sorted(self.tasks.values(), key=lambda x: x.created_at, reverse=True)]
        for row in rows:
            row["in_flight"] = bool(in_flight and row["task_id"] == in_flight.task_id)
            if row["in_flight"]:
                # The write-ahead lock is not a fault while its own transaction is still running.
                row.update(status=previous, last_error="")
        self._snapshot = rows

    def task_snapshot(self, include_closed: bool = False) -> list[dict[str, Any]]:
        """Never waits. Refreshes when the engine is idle, else serves the last published state."""
        if self._lock.acquire(blocking=False):
            try:
                self._publish()
            finally:
                self._lock.release()
        return [row for row in self._snapshot if include_closed or row["status"] != "CLOSED"]

    def set_market(self, observations: dict[str, Observation]) -> None:
        self._market = observations

    def _fresh_market(self, pool: str, max_age: float = 120.0) -> Observation | None:
        obs = self._market.get(pool)
        return obs if obs and time.time() - obs.ts <= max_age else None

    def _notify(self, text: str) -> None:
        """Queue Telegram messages so a slow network never holds the engine lock."""
        if not notify.is_configured() or os.environ.get("FARMER_OFFLINE") == "1":
            return
        try:
            self._outbox.put_nowait(text)
        except queue.Full:
            return
        if self._sender is None:
            self._sender = threading.Thread(target=self._send_loop, daemon=True, name="farmer-notify")
            self._sender.start()

    def _send_loop(self) -> None:
        while True:
            notify.send_telegram(self._outbox.get())

    def _save(self) -> None:
        payload = {
            "tasks": [t.to_dict() for t in self.tasks.values()],
            "spawn_history": self._spawn_history[-200:],
        }
        tmp = self.state_path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(self.state_path)
        self._publish()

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

    def _read_receipts(self, task):
        path = self.data_dir / "intents" / (task.operation_id + ".jsonl")
        task.reconciliation = []
        if path.exists():
            for line in path.read_text().splitlines():
                try:
                    task.reconciliation.append(json.loads(line))
                except ValueError:
                    break  # A crash during append must leave the task blocked.

    def _execute(self, task, args):
        if task.status == "requires_attention":
            raise ValueError("Reconcile the pending operation first")
        if os.getenv("FARMER_OFFLINE") == "1" or os.getenv("FARMER_LIVE") != "1":
            raise ValueError("Explicit FARMER_LIVE=1 required outside offline mode")
        existed = task.task_id in self.tasks
        previous = task.status
        task.operation_id = uuid.uuid4().hex
        path = self.data_dir / "intents" / (task.operation_id + ".jsonl")
        path.parent.mkdir(exist_ok=True)
        task.status = "requires_attention"
        task.last_error = "confirmation_unknown"
        task.reconciliation = []
        self.tasks[task.task_id] = task
        self._save()  # Write ahead of the subprocess, including a brand new open.
        res: dict[str, Any] = {}
        self._publish(in_flight=task, previous=previous)
        try:
            if args[1] in ("rebalance_to_ask", "close_task"):
                if task.pending_tok and not int(task.pending_token_raw):
                    raise ValueError("Missing prior receipt")
                args.extend(["--carried-token-raw", task.pending_token_raw])
            started = time.monotonic()
            res = node_bridge.run_executor(args + ["--live", "--mint", task.token_mint,
                                                   "--intent", str(path.resolve())])
            if self.on_live_call:
                self.on_live_call(args[1], 1000 * (time.monotonic() - started), res)
            self._read_receipts(task)
            signed = [r["sig"] for r in task.reconciliation if r.get("state") == "signed"]
            refused = [r["sig"] for r in task.reconciliation if r.get("state") == "preflight_refused"]
            if (not res.get("ok") and res.get("preSend") is True
                    and (len(signed) == 0 or (len(signed) == len(refused) and set(signed) == set(refused)))):
                err_msg = str(res.get("error") or "Execution refused before submission")
                if not existed:
                    self.tasks.pop(task.task_id, None)
                else:
                    task.status = previous
                    task.last_error = err_msg
                    task.add_event("PREFLIGHT", err_msg)
                self._save()
                raise ValueError(err_msg)
            settled = [r for r in task.reconciliation if r["state"] == "settled"]
            if signed != [r["sig"] for r in settled] or len(signed) != len(set(signed)):
                raise ValueError("Unresolved or repeated signature")
            if args[1] != "open_bid":
                closes = [r for r in settled if r["leg"] == "close"]
                if not closes or res["closeSignatures"] != [r["sig"] for r in closes]:
                    raise ValueError("Close signatures missing")
                tokens = sum(int(r["tokenRaw"]) for r in closes)
                if (tokens != int(res["receivedTokenRaw"]) or
                        int(res["receivedSolRaw"]) != sum(int(r["solRaw"]) for r in closes)
                        or not 0 <= int(res["tokenDecimals"]) <= 255):
                    raise ValueError("Close receipt mismatch")
                available = tokens + int(task.pending_token_raw)
            if args[1] != "close_task":
                int(res["minBinId"])
                int(res["maxBinId"])
                if settled[-1]["leg"] != "open" or res["signature"] != signed[-1]:
                    raise ValueError("Open receipt mismatch")
            if args[1] == "rebalance_to_ask":
                if int(res["compoundedTokenRaw"]) != available or int(settled[-1]["tokenRaw"]) != -available:
                    raise ValueError("Invalid token deposit")
            if args[1] == "close_task":
                float(res["swap"]["outSol"])
                if "--sell-to-sol" in args and available:
                    if (settled[-1]["leg"] != "swap" or int(settled[-1]["tokenRaw"]) != -available
                            or res["swap"]["sig"] != signed[-1]):
                        raise ValueError("Missing swap receipt")
            if (not res.get("ok") or not settled or res.get("action") != args[1]
                    or res.get("feeLamports") != sum(r["feeLamports"] for r in settled)
                    or res.get("rentLamports") != sum(r["rentLamports"] for r in settled)
                    or (args[1] != "close_task" and not res.get("position"))
                    or (args[1] == "close_task" and not res.get("swap", {}).get("ok"))):
                raise ValueError("Reconciliation required")
        except ValueError as exc:
            if task.status != "requires_attention" or task.task_id not in self.tasks:
                raise
            self._read_receipts(task)
            task.add_event("ATTENTION", "Check signatures and positions before any further action")
            task.add_event("CAUSE", _cause(args[1], res, exc))
            self._save()
            raise RuntimeError("confirmation_unknown: reconciliation required")
        except Exception as exc:
            self._read_receipts(task)
            task.add_event("ATTENTION", "Check signatures and positions before any further action")
            task.add_event("CAUSE", _cause(args[1], res, exc))
            self._save()
            raise RuntimeError("confirmation_unknown: reconciliation required") from exc
        task.tx_costs_sol += res["feeLamports"] / 1e9
        task.rent_locked_sol += res["rentLamports"] / 1e9
        task.status = previous
        task.last_error = ""
        return res

    @serialized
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
        max_hold_hours: float | None = 4.0,
        crowding_drop_pct: float | None = None,
        strategy_id: str = "",
        sol_is_x: bool = False,
        price_unit: str = "",
        cfg: dict[str, Any] | None = None,
    ) -> FarmerTask:
        if any(t.status != "CLOSED" and (t.pool == pool or (token_mint and t.token_mint == token_mint))
               for t in self.tasks.values()):
            raise ValueError("Active or unresolved task already exists for mint/pool")
        if not math.isfinite(start_sol) or start_sol < 0.01:
            raise ValueError("Start liquidity must be >= 0.01 SOL")
        n_bins = max(1, min(15, int(bins)))
        lim = clean_limits(limits)
        for name, value in (("max_hold_hours", max_hold_hours), ("crowding_drop_pct", crowding_drop_pct),
                            ("entry_price", entry_price), ("base_fee_pct", base_fee_pct)):
            if value is not None and (not math.isfinite(value) or value < 0):
                raise ValueError(f"{name} must be a finite number")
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
            entry_bin_id=int(active_bin_id),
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
            max_hold_hours=max_hold_hours,
            crowding_drop_pct=crowding_drop_pct or None,
            strategy_id=str(strategy_id)[:32],
            sol_is_x=bool(sol_is_x),
            price_unit=price_unit,
        )

        if not task.dry_run:
            if (os.getenv("FARMER_OFFLINE") == "1" or os.getenv("FARMER_LIVE") != "1"
                    or not token_mint or not task.stop_loss_pct or not -100 < float(task.stop_loss_pct) < 0
                    or not api.rugcheck_summary(token_mint).get("verified")):
                raise ValueError("Live preflight refused: check mode, stop loss and mint risk")
            fcfg = (cfg or {}).get("farmer") or {}
            res = self._execute(task,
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
            task.position_pubkey = res.get("position")
            task.active_bin_id = int(res.get("activeBinId", active_bin_id))
            task.lower_bin_id = int(res["minBinId"])
            task.upper_bin_id = int(res["maxBinId"])
            if res.get("activePrice"):
                task.entry_price = float(res["activePrice"])
                task.current_price = task.entry_price
            task.add_event("OPEN", f"Live BID opened {n_bins} bin(s) [{task.lower_bin_id}..{task.upper_bin_id}]")
        else:
            task.position_pubkey = f"PAPER-{tid}"
            task.tx_costs_sol = 0.00002
            task.add_event("OPEN", f"Dry-Run BID opened {n_bins} bin(s) with {start_sol:.3f} SOL")

        with self._lock:
            self.tasks[tid] = task
            self._spawn_history.append({"ts": int(time.time()), "pool": pool, "task_id": tid})
            self._save()

        self._notify(
            f"<b>Farmer Started</b> {'[DRY-RUN]' if task.dry_run else '[LIVE]'}\n"
            f"{task.symbol}/SOL · {task.bins} bin(s) · {task.initial_sol:.3f} SOL"
        )
        return task

    def pause_task(self, task_id: str) -> FarmerTask:
        with self._lock:
            task = self.tasks.get(task_id)
            if not task or task.status in ("CLOSED", "requires_attention"):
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
            if not task or task.status in ("CLOSED", "requires_attention"):
                raise KeyError("Task not found")
            task.status = "RUNNING"
            task.updated_at = int(time.time())
            task.add_event("START", "Rebalancing resumed")
            self._save()
            return task

    def reconcile_task(self, task_id: str, *, resolution: str = "pause", note: str = "") -> FarmerTask:
        """Record explicit operator verification to release a requires_attention lock.
        Never retries a transaction or auto-resumes live execution."""
        if resolution not in ("pause", "close"):
            raise ValueError("resolution must be 'pause' or 'close'")
        with self._lock:
            task = self.tasks.get(task_id)
            if not task:
                raise KeyError("Task not found")
            if task.status != "requires_attention":
                raise ValueError("Task does not require reconciliation")
            now = int(time.time())
            clean_note = str(note or "").strip()[:160]
            task.last_error = ""
            task.oor_since_ts = None
            task.updated_at = now
            if resolution == "close":
                task.status = "CLOSED"
                task.closed_at = now
                task.close_reason = f"Reconciled: {clean_note}" if clean_note else "Operator reconciled (closed)"
                task.add_event("RECONCILED", task.close_reason)
            else:
                task.status = "STOPPED"
                msg = f"Operator reconciled (paused): {clean_note}" if clean_note else "Operator reconciled (paused)"
                task.add_event("RECONCILED", msg)
            self._save()
            return task

    def update_limits(self, task_id: str, limits: dict[str, Any]) -> FarmerTask:
        with self._lock:
            task = self.tasks.get(task_id)
            if not task or task.status in ("CLOSED", "requires_attention"):
                raise KeyError("Active task not found")
            cleaned = clean_limits(limits)  # Validate everything before changing anything.
            if not task.dry_run and "stop_loss_pct" in cleaned and cleaned["stop_loss_pct"] is None:
                raise ValueError("A live task must keep a stop loss")
            for k, v in cleaned.items():
                setattr(task, k, v)
            task.updated_at = int(time.time())
            task.add_event("LIMITS", "Updated TP/SL/TSL limits")
            self._save()
            return task

    def topup_sol(self, task_id: str, amount_sol: float) -> FarmerTask:
        if not math.isfinite(amount_sol) or amount_sol < 0.01:
            raise ValueError("Top-up must be >= 0.01 SOL")
        with self._lock:
            task = self.tasks.get(task_id)
            if not task or task.status in ("CLOSED", "requires_attention"):
                raise KeyError("Active task not found")
            task.initial_sol = round(task.initial_sol + amount_sol, 6)
            if task.dry_run and task.side == "BID_SOL":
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

    def observe_crowding(self, row, cfg):
        """Compare like-for-like target bin shares across fresh, ordered scans."""
        settings = cfg.get("microstructure", {})
        if (not row.get("depth_verified") or not row.get("oldest_observation")
                or not 0 <= time.time() - row["oldest_observation"] <= settings.get("max_age_sec", 120)):
            return
        with self._lock:
            for task in self.tasks.values():
                if (task.pool != row["pool"] or task.status != "RUNNING" or row.get("slot") is None
                        or task.crowding_slot >= row["slot"]):
                    continue
                task.crowding_slot = row["slot"]
                task.active_tvl_sol = row["active_tvl_sol"]
                target = task.upper_bin_id if task.side == "BID_SOL" else task.lower_bin_id
                direction = -1 if row.get("sol_is_x") else 1
                depth = next((b["totalSolEq"] for b in row["bins_depth"]
                              if direction * b["binId"] == target), None)
                if depth is None or depth <= 0:
                    continue
                owned = (task.principal_sol + task.principal_tok * task.current_price) / task.bins
                if owned <= 0:
                    continue
                share = min(100, 100 * owned / (depth + (owned if task.dry_run else 0)))
                if target != task.crowding_bin:
                    task.crowding_bin = target
                    task.initial_bin_share_pct = share
                    task.crowding_exit = False
                task.current_bin_share_pct = share
                decline = 100 * (1 - share / task.initial_bin_share_pct)
                drop = task.crowding_drop_pct or settings.get("crowding_drop_pct", 50)
                if decline >= drop and not task.crowding_exit:
                    task.crowding_exit = True
                    task.add_event("crowding_exit", f"Target bin share down {decline:.1f}%")
                row["crowding_exit"] = task.crowding_exit
                self._save()
                if task.crowding_exit and (task.crowding_drop_pct or settings.get("crowding_exit_enabled") is True):
                    self.close_task(task.task_id, reason="crowding_exit", cfg=cfg)
                return

    def step_task(
        self,
        task_id: str,
        *,
        new_active_bin_id: int,
        new_price: float,
        now_ts: float | None = None,
        cfg: dict[str, Any] | None = None,
        fill: dict[str, float] | None = None,
        position: dict[str, Any] | None = None,
        observed: bool = False,
    ) -> dict[str, Any]:
        """Advance one task by one price/bin observation. Handles zero-swap ping-pong,
        dual-side fee stacking, anti-whipsaw confirmation, and TP/SL/TSL auto-close.

        `observed` marks a paper step driven by market prices. The bin then has to be fully crossed
        before it converts, and each rebalance waits for a transaction landing delay."""
        now = time.time() if now_ts is None else float(now_ts)
        with self._lock:
            task = self.tasks.get(task_id)
            if not task or task.status in ("CLOSED", "requires_attention"):
                return {"action": "none"}

            prev_bin = task.active_bin_id
            task.active_bin_id = int(new_active_bin_id)
            if new_price > 0:
                task.current_price = float(new_price)
            task.updated_at = int(now)

            # In Dry-Run mode, simulate fee accrual & conversion when price traverses the bin range
            if task.dry_run:
                self._simulate_bin_fill(task, prev_bin, int(new_active_bin_id), fill, strict=observed)
            elif position and position.get("position") == task.position_pubkey:
                task.principal_sol = position["solAmt"] + position["feeSol"]
                task.principal_tok = position["tokAmt"] + position["feeTok"]
            else:
                return {"action": "await_position"}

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
            if observed and task.dry_run and ((oor_dir == "TO_ASK" and task.principal_tok <= 0)
                                              or (oor_dir == "TO_BID" and task.principal_sol <= 0)):
                oor_dir = None  # Touched but not crossed: nothing has converted yet.
            if oor_dir is None:
                task.oor_since_ts = None
                self._save()
                return {"action": "hold", "task": task.to_dict()}

            if task.oor_since_ts is None:
                task.oor_since_ts = now
                if task.rebalance_delay_sec > 0 or (observed and task.dry_run):
                    self._save()
                    return {"action": "oor_waiting", "task": task.to_dict()}

            wait = task.rebalance_delay_sec
            if observed and task.dry_run:
                wait += CostModel.from_config(cfg or {}).lag(f"{task.task_id}:{task.rebalance_count}")
            if (now - task.oor_since_ts) < wait:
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

    def observe_price(self, task_id: str, price: float, now_ts: float, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        """Advance a paper task from a SOL-per-token quote."""
        with self._lock:
            task = self.tasks.get(task_id)
            if not task or not task.dry_run or task.status != "RUNNING" or not math.isfinite(price) or price <= 0:
                return {"action": "none"}
            if task.price_unit != "sol":
                # Tasks opened from a USD display price: anchor here, keeping any token's current value.
                scale = task.current_price / price
                task.principal_tok *= scale
                task.pending_tok *= scale
                task.entry_bin_id, task.entry_price, task.current_price = task.active_bin_id, price, price
                task.price_unit = "sol"
                task.add_event("ANCHOR", "Price anchored to the pool's SOL quote")
                self._recompute_pnl(task)
                self._save()
                return {"action": "anchored", "task": task.to_dict()}
            new_bin = bin_from_anchor(price, task.entry_price, task.entry_bin_id, task.bin_step_bps)
            fill = crossing_fill(self._fresh_market(task.pool), task.principal_sol + task.principal_tok * price)
            return self.step_task(task_id, new_active_bin_id=new_bin, new_price=price, now_ts=now_ts, cfg=cfg,
                                  fill=fill, observed=True)

    def _simulate_bin_fill(self, task, prev_bin, new_bin, fill=None, strict=False):
        """Model conversion at the resting price. Only measured flow earns fees."""
        bid = task.side == "BID_SOL"
        edge = int(strict)
        if not (new_bin <= task.lower_bin_id - edge and task.principal_sol > 0 if bid
                else new_bin >= task.upper_bin_id + edge and task.principal_tok > 0):
            return
        resting = (task.lower_bin_id + task.upper_bin_id) / 2
        price = task.entry_price * (1 + task.bin_step_bps / 10000) ** (resting - task.entry_bin_id)
        value = task.principal_sol if bid else task.principal_tok * price
        if fill:
            volume, share, loss = (float(fill[k]) for k in ("volume_sol", "share", "markout_bps"))
            if all(math.isfinite(v) for v in (volume, share, loss)) and volume >= 0 and 0 < share <= 1 and loss >= 0:
                owned = min(value, volume * share)
                fee = owned * float(fill.get("fee_pct", task.base_fee_pct)) / 100
                task.fees_earned_sol += fee
                # Only residual execution markout beyond the inventory price move.
                penalty = owned * loss / 10000
                task.paper_markout_sol += penalty
                if strict and fee_asset("buy" if bid else "sell", None, task.sol_is_x) == "tok":
                    task.pending_tok += fee / price
                    task.pending_sol -= penalty
                else:
                    task.pending_sol += fee - penalty
        if bid:
            task.principal_tok += value / price
            task.principal_sol = 0
        else:
            task.principal_sol += value
            task.principal_tok = 0

    def _execute_rebalance(self, task: FarmerTask, direction: str, cfg: dict[str, Any] | None = None) -> str:
        fcfg = (cfg or {}).get("farmer") or {}
        task.oor_since_ts = None
        task.crowding_bin = None
        task.crowding_exit = False
        n = task.bins

        if direction in ("TO_ASK", "RECENTER_ASK"):
            if direction == "TO_ASK":
                task.consecutive_down_flips += 1
            if not task.dry_run:
                res = self._execute(task,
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
                task.principal_sol = 0
                task.pending_token_raw = "0"
                task.pending_tok = 0
                task.principal_tok = int(res["compoundedTokenRaw"]) / 10**res["tokenDecimals"]
                task.pending_sol += int(res["receivedSolRaw"]) / 1e9
                task.position_pubkey = res.get("position")
                task.lower_bin_id = int(res["minBinId"])
                task.upper_bin_id = int(res["maxBinId"])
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
        extra_sol = task.pending_sol + task.pending_topup_sol
        if not task.dry_run:
            res = self._execute(task,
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
            task.position_pubkey = res.get("position")
            task.lower_bin_id = int(res["minBinId"])
            task.upper_bin_id = int(res["maxBinId"])
            task.principal_sol = float(res["compoundedSol"])
            task.principal_tok = 0
            task.pending_token_raw = str(int(task.pending_token_raw) + int(res["receivedTokenRaw"]))
            task.pending_tok = int(task.pending_token_raw) / 10**res["tokenDecimals"]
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

    def _charge_paper_exit(self, task: FarmerTask, tokens: float, cfg: dict[str, Any]) -> None:
        """Sell a paper task's tokens at a realistic price instead of at mid."""
        obs = self._fresh_market(task.pool)
        if obs is None or task.price_unit != "sol":
            obs = Observation(time.time(), task.pool, task.token_mint, 0, task.current_price, task.bin_step_bps,
                              base_fee_pct=task.base_fee_pct)
        quote = exit_quote(tokens, obs, CostModel.from_config(cfg).jupiter_slippage_pct)
        task.exit_cost_sol = round(quote["cost"], 9)
        task.current_price = obs.price
        task.principal_sol += max(0.0, tokens * obs.price - quote["cost"])
        task.principal_tok = task.pending_tok = 0.0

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
            if task.status == "requires_attention":
                raise ValueError("Reconciliation required")
            if task.status == "CLOSED":
                return task

            fcfg = (cfg or {}).get("farmer") or {}
            do_sell = fcfg.get("jupiter_sell_on_close", True) if sell_to_sol is None else bool(sell_to_sol)

            if not task.dry_run and not task.position_pubkey:
                raise ValueError("Missing live position, reconciliation required")
            if not task.dry_run:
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
                    jup_slip = max(0.5, float(fcfg.get("jupiter_slippage_pct", 3.0)))
                    stop = float(task.stop_loss_pct or 0)
                    has_valid_sl = -100 < stop < 0
                    # If Stop-Loss is already breached or this is an emergency/manual red exit,
                    # do NOT clamp slippage to 0 bps or enforce an unreachable pre-dump floor
                    # (which would leave the user holding 100% of a dumping token after close!).
                    # Jupiter's own slippageBps still guards against sandwiching off live market price.
                    if has_valid_sl and task.pnl_pct > stop and not reason.startswith(("SL hit", "Anti-freefall")):
                        remaining_pct = min(jup_slip, max(0.5, task.pnl_pct - stop))
                        floor = (task.initial_sol * (1 + stop / 100) + task.tx_costs_sol
                                 - task.pending_sol - task.pending_topup_sol)
                        floor_lamports = max(0, math.ceil(floor * 1e9))
                    else:
                        remaining_pct = jup_slip
                        floor_lamports = 0
                    args.extend(["--sell-to-sol", "--remaining-pct", f"{remaining_pct:.4f}",
                                 "--floor-lamports", str(floor_lamports)])
                res = self._execute(task, args)
                task.principal_sol = int(res["receivedSolRaw"]) / 1e9 + res["swap"]["outSol"]
                if do_sell:
                    task.pending_tok = 0
                    task.pending_token_raw = "0"
                task.principal_tok = (0 if do_sell else int(res["receivedTokenRaw"]) / 10**res["tokenDecimals"])
            else:
                task.tx_costs_sol = round(task.tx_costs_sol + 0.00002, 6)
                held = task.principal_tok + task.pending_tok
                if do_sell and held > 0:
                    self._charge_paper_exit(task, held, cfg or {})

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
                    "token_mint": task.token_mint,
                    "opened_at": task.created_at,
                    "rent_locked_sol": task.rent_locked_sol,
                    "paper_markout_sol": task.paper_markout_sol,
                    "crowding_exit": task.crowding_exit,
                    "operation_id": task.operation_id,
                    "exit_cost_sol": task.exit_cost_sol,
                    "simulated": task.simulated,
                    "strategy_id": task.strategy_id,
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
            self._notify(
                f"<b>Farmer Closed</b> {'[DRY-RUN]' if task.dry_run else '[LIVE]'}\n"
                f"{task.symbol}/SOL · {reason}\n"
                f"PnL: <b>{task.pnl_sol:+.4f} SOL ({task.pnl_pct:+.2f}%)</b> | Fees: {task.fees_earned_sol:.4f} SOL"
            )
            return task

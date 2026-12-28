"""Two-stage graduation gate for paper presets, and the immutable strategy lock.

QUALIFIED   first point where 20+ closed cycles on 5+ tokens pass every profit check.
CONFIRMED   the same frozen params then pass on the next 30 cycles, counting only tokens
            that were never traded before qualification (10+ of them), with a bootstrap p <= 0.10.
REJECTED    the single confirmation look failed. A new preset version has to start over.

Status is a pure function of the paper journal, so a restart cannot change a verdict.
"""
from __future__ import annotations

import hashlib
import json
import random
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from .math1bin import TREND_GATE_OFF, supertrend_allows_entry, trend_gate_allows_entry
from .paper_sim import EXCLUDING_FLAGS, finite
from .settings import atomic_write_text

MIN_CYCLES, MIN_TOKENS = 20, 5
CONFIRM_CYCLES, CONFIRM_TOKENS, CONFIRM_P = 30, 10, 0.10
MIN_PROFIT_FACTOR = 1.25
MAX_DRAWDOWN_PCT = 10.0
MAX_EXCLUDED_PCT = 20.0
MIN_OVERRIDE_CHARS = 10


def is_evidence(row: dict[str, Any]) -> bool:
    return not EXCLUDING_FLAGS.intersection(row.get("flags") or [])


def metrics(rows: list[dict[str, Any]], bankroll_sol: float) -> dict[str, Any]:
    """Statistics over one ledger's closed cycles, in close order. Uses `true_net_pnl_sol` only."""
    used = [r for r in rows if is_evidence(r)]
    pnl = [float(r["true_net_pnl_sol"]) for r in used]
    by_token: dict[str, float] = defaultdict(float)
    for r, p in zip(used, pnl):
        by_token[r["token_mint"]] += p
    net, count = sum(pnl), len(pnl)
    wins, losses = sum(p for p in pnl if p > 0), -sum(p for p in pnl if p < 0)
    equity = peak = drawdown = 0.0
    curve = []
    for r, p in zip(used, pnl):
        equity += p
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
        curve.append([r["closed_at"], round(equity, 6)])
    size = sum(float(r["initial_sol"]) for r in used) / count if count else 0.0

    def bp(total: float, cycles: int) -> float | None:
        return round(10_000 * total / cycles / size, 2) if cycles > 0 and size else None

    best_token = max(by_token, key=by_token.get) if by_token else None
    token_cycles = sum(1 for r in used if r["token_mint"] == best_token)
    return {
        "cycles": count, "tokens": len(by_token), "excluded": len(rows) - count,
        "excluded_pct": round(100 * (len(rows) - count) / len(rows), 1) if rows else 0.0,
        "net_sol": round(net, 6), "ev_bp": bp(net, count),
        "loto_bp": bp(net - by_token[best_token], count - token_cycles) if len(by_token) > 1 else None,
        "loco_bp": bp(net - max(pnl), count - 1) if count > 1 else None,
        # No losing cycle yet: the ratio is undefined, not infinite.
        "profit_factor": round(wins / losses, 3) if losses else None,
        "no_losses": bool(count and not losses),
        "win_rate_pct": round(100 * sum(1 for p in pnl if p > 0) / count, 1) if count else None,
        "max_drawdown_pct": round(100 * drawdown / bankroll_sol, 2) if bankroll_sol else None,
        "curve": curve[::max(1, len(curve) // 200)][:-1] + curve[-1:],
        "waterfall": {k: round(sum(float(r.get(k) or 0) for r in used), 6) for k in (
            "gross_fee_sol", "adverse_markout_sol", "priority_and_tx_fee_sol", "exit_slippage_sol",
            "transfer_tax_sol", "rent_friction_sol", "bin_array_rent_sol", "true_net_pnl_sol")},
        "unscored_chatter_sol": round(sum(float(r.get("unscored_chatter_sol") or 0) for r in used), 6),
    }


def bootstrap_p(rows: list[dict[str, Any]], draws: int = 2000, seed: int = 42) -> float | None:
    """Share of token-block resamples with no profit. Tokens stay whole: their cycles correlate."""
    blocks: dict[str, float] = defaultdict(float)
    for r in rows:
        blocks[r["token_mint"]] += float(r["true_net_pnl_sol"])
    values = list(blocks.values())
    if len(values) < 2:
        return None
    rng = random.Random(seed)
    return sum(sum(rng.choices(values, k=len(values))) <= 0 for _ in range(draws)) / draws


def checks(m: dict[str, Any], min_cycles: int, min_tokens: int) -> list[dict[str, Any]]:
    def row(key, label, value, need, ok):
        return {"key": key, "label": label, "value": value, "need": need, "ok": bool(ok)}

    pf, dd = m["profit_factor"], m["max_drawdown_pct"]
    return [
        row("cycles", "Closed cycles", m["cycles"], f">= {min_cycles}", m["cycles"] >= min_cycles),
        row("tokens", "Distinct tokens", m["tokens"], f">= {min_tokens}", m["tokens"] >= min_tokens),
        row("net", "True net SOL", m["net_sol"], "> 0", m["net_sol"] > 0),
        row("loto", "Net without best token (bp)", m["loto_bp"], "> 0", (m["loto_bp"] or 0) > 0),
        row("loco", "Net without best cycle (bp)", m["loco_bp"], "> 0", (m["loco_bp"] or 0) > 0),
        row("pf", "Profit factor", "no losses" if m["no_losses"] else pf, f">= {MIN_PROFIT_FACTOR}",
            m["no_losses"] or (pf or 0) >= MIN_PROFIT_FACTOR),
        row("dd", "Max drawdown (% bankroll)", dd, f"<= {MAX_DRAWDOWN_PCT:g}", dd is not None and dd <= MAX_DRAWDOWN_PCT),
        row("excluded", "Excluded cycles (%)", m["excluded_pct"], f"<= {MAX_EXCLUDED_PCT:g}",
            m["excluded_pct"] <= MAX_EXCLUDED_PCT),
    ]


def graduate(rows: list[dict[str, Any]], *, bankroll_sol: float, open_marks: list[float | None] = (),
             skip: int = 0) -> dict[str, Any]:
    """Walk one strategy version's realistic cycles in journal order and return its verdict.

    The journal is append-only, so `skip` lets a caller avoid rechecking prefixes that failed.
    """
    current = metrics(rows, bankroll_sol)
    result: dict[str, Any] = {"status": "NOT_ENOUGH_DATA", "qualified_at": None, "confirm": None, "p_value": None,
                              "checks": checks(current, MIN_CYCLES, MIN_TOKENS)}
    if current["cycles"] >= MIN_CYCLES and current["tokens"] >= MIN_TOKENS:
        result["status"] = "NOT_QUALIFIED"

    qualified = None
    for n in range(max(MIN_CYCLES, skip + 1), len(rows) + 1):
        window = checks(metrics(rows[:n], bankroll_sol), MIN_CYCLES, MIN_TOKENS)
        if all(c["ok"] for c in window):
            qualified = n
            result["checks"] = window  # Frozen: this is what qualified, not today's numbers.
            break
    if qualified is not None:
        result["qualified_at"] = cutoff = rows[qualified - 1]["closed_at"]
        known = {r["token_mint"] for r in rows if r["opened_at"] <= cutoff}
        fresh = [r for r in rows if r["opened_at"] > cutoff and r["token_mint"] not in known]
        sample, seen, count = [], set(), 0
        for r in fresh:
            sample.append(r)
            if is_evidence(r):
                count += 1
                seen.add(r["token_mint"])
            if count >= CONFIRM_CYCLES and len(seen) >= CONFIRM_TOKENS:
                break
        m = metrics(sample, bankroll_sol)
        confirm_checks = checks(m, CONFIRM_CYCLES, CONFIRM_TOKENS)
        result["status"] = "QUALIFIED"
        if confirm_checks[0]["ok"] and confirm_checks[1]["ok"]:
            # One look at one fixed sample. Waiting for a luckier moment is not possible.
            p = bootstrap_p([r for r in sample if is_evidence(r)])
            result["p_value"] = p
            confirm_checks.append({"key": "p", "label": "Bootstrap p-value", "value": p,
                                   "need": f"<= {CONFIRM_P}", "ok": p is not None and p <= CONFIRM_P})
            result["status"] = "CONFIRMED" if all(c["ok"] for c in confirm_checks) else "REJECTED"
        result["confirm"] = {"cycles": m["cycles"], "tokens": m["tokens"], "net_sol": m["net_sol"],
                             "checks": confirm_checks}

    result["scanned"] = len(rows) if qualified is None else qualified - 1
    marks = [m for m in open_marks if m is not None]
    drag = sum(marks)
    result["open_mark_sol"] = round(drag, 6)
    result["net_with_open_sol"] = round(current["net_sol"] + drag, 6)
    result["blockers"] = []
    if result["status"] != "CONFIRMED":
        result["blockers"].append(f"Status is {result['status']}, not CONFIRMED")
    if result["net_with_open_sol"] <= 0:
        result["blockers"].append("Net is not positive once open cycles are valued at exit")
    if current["excluded_pct"] > MAX_EXCLUDED_PCT:
        result["blockers"].append(f"{current['excluded_pct']}% of cycles are excluded")
    result["lockable"] = not result["blockers"]
    return result


def stress_badge(m: dict[str, Any]) -> str:
    if m["cycles"] < MIN_CYCLES or m["tokens"] < MIN_TOKENS or m["excluded_pct"] > MAX_EXCLUDED_PCT:
        return "NOT_ENOUGH_DATA"
    return "SURVIVES" if m["net_sol"] > 0 and (m["loto_bp"] or 0) > 0 else "FAILS"


def entry_blocks(params: dict[str, Any], row: dict[str, Any]) -> list[str]:
    """Reasons a screener row does not meet a strategy's entry rules. Unknown data blocks."""
    blocks = []
    if not row.get("asym_pass"):
        blocks.append("Fails the asymmetrical filter")
    if row.get("hard_bans"):
        blocks.append("Hard ban active")
    if params.get("min_effective_ratio") and float(row.get("effective_ratio") or 0) < params["min_effective_ratio"]:
        blocks.append(f"Effective ratio below {params['min_effective_ratio']}x")
    if params.get("min_wall_ratio"):
        wall = row.get("support_wall_ratio")
        if wall is None or wall < params["min_wall_ratio"]:
            blocks.append(f"Support wall below {params['min_wall_ratio']}x or unverified")
    if params.get("refuse_air_pocket") and row.get("air_pocket_risk") is not False:
        blocks.append("Air pocket or unverified depth")
    min_trend = finite(params.get("min_trend_pct"))
    if min_trend is not None and min_trend > TREND_GATE_OFF:
        trend_pct = finite(row.get("ema_trend_pct"))
        if not trend_gate_allows_entry(trend_pct, min_trend):
            blocks.append(f"EMA trend below {min_trend:+.2f}% or unverified")
    st_mult = finite(params.get("supertrend_mult"))
    if st_mult is not None and st_mult > 0.0:
        raw_bull = row.get("supertrend_bull")
        st_bull = raw_bull if isinstance(raw_bull, bool) else None
        if not supertrend_allows_entry(st_bull, st_mult):
            blocks.append("SuperTrend not BULL or unverified")
    return blocks


def _digest(lock: dict[str, Any]) -> str:
    body = {k: v for k, v in lock.items() if k != "digest"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, allow_nan=False).encode()).hexdigest()


class StrategyLock:
    """`locked_strategy.json`: the current lock plus every earlier one, written atomically.

    A lock is a record and a set of form defaults. It never enables live trading.
    """

    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "locked_strategy.json"
        self._mutex = threading.Lock()

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"schema": 1, "current": None, "history": []}
        except (OSError, ValueError) as exc:
            raise ValueError("locked_strategy.json is unreadable, so no lock is applied") from exc
        try:
            locks = [*data["history"], *([data["current"]] if data["current"] else [])]
            intact = all(lock["digest"] == _digest(lock) for lock in locks)
        except (KeyError, TypeError, ValueError, AttributeError):
            intact = False
        if not intact:
            raise ValueError("locked_strategy.json was changed outside the app, so no lock is applied")
        return data

    def view(self) -> dict[str, Any]:
        with self._mutex:
            try:
                data = self._load()
                return {"current": data["current"], "versions": len(data["history"]) + bool(data["current"]), "error": None}
            except ValueError as exc:
                return {"current": None, "versions": None, "error": str(exc)}

    def lock(self, *, strategy_id: str, name: str, params: dict[str, Any], verdict: dict[str, Any],
             proof: dict[str, Any], confirm: Any, override_reason: Any = "") -> dict[str, Any]:
        if confirm is not True:
            raise ValueError("Explicit confirmation is required")
        reason = str(override_reason or "").strip()[:500]
        if not verdict["lockable"] and len(reason) < MIN_OVERRIDE_CHARS:
            raise ValueError(f"Override reason of {MIN_OVERRIDE_CHARS}+ characters required: "
                             + "; ".join(verdict["blockers"]))
        with self._mutex:
            data = self._load()
            history = [*data["history"], *([data["current"]] if data["current"] else [])]
            entry = {"version": len(history) + 1, "strategy_id": strategy_id, "name": name,
                     "params": {k: v for k, v in params.items() if k != "dry_run"},
                     "paper_proof_stats": proof, "status_at_lock": verdict["status"],
                     "blockers_at_lock": verdict["blockers"], "locked_at": int(time.time()),
                     "override_reason": None if verdict["lockable"] else reason}
            entry["digest"] = _digest(entry)
            atomic_write_text(self.path, json.dumps({"schema": 1, "current": entry, "history": history},
                                                    indent=2, allow_nan=False))
            return entry

    def unlock(self) -> None:
        with self._mutex:
            data = self._load()
            if data["current"]:
                data["history"].append(data["current"])
                data["current"] = None
                atomic_write_text(self.path, json.dumps(data, indent=2, allow_nan=False))

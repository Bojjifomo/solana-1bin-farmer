"""Quantitative 1-Bin Meteora DLMM Open/Exit Backtester (stdlib only, zero lookahead).

Replays 1-minute price paths across 5 market regimes (Sideways Ping-Pong, Post-Pump Chop,
Slow Bleed, Flash Dump, Uptrend) and evaluates True Net PnL =
  (Final SOL + Stacked Fees) - Initial SOL - LVR - Tx Gas - Rebalance Swap Slippage/Tax - Exit Swap Slippage/Tax.

Also supports custom OHLCV candle replay (from Meteora API or user JSON) and LORO
(Leave-One-Regime-Out) robustness scoring.
"""
from __future__ import annotations

import math
from collections import defaultdict
from statistics import mean
import random
from dataclasses import asdict, dataclass
from typing import Any

from .math1bin import evaluate_limits


@dataclass(frozen=True)
class BacktestParams:
    bin_step_bps: int = 100
    base_fee_pct: float = 2.0
    bins: int = 1
    initial_sol: float = 1.0
    zero_swap_rebalance: bool = True
    compound_fees: bool = True
    anti_wick_ticks: int = 1          # consecutive OOR ticks before rebalancing
    max_consecutive_down_flips: int | None = 4
    take_profit_pct: float | None = 25.0
    stop_loss_pct: float | None = -8.0
    tsl_trigger_pct: float | None = 8.0
    tsl_drop_pct: float | None = 4.0
    exit_swap_slippage_pct: float = 1.2
    token_tax_pct: float = 0.0
    tx_fee_sol: float = 0.00003


@dataclass
class BacktestResult:
    regime: str
    params_label: str
    initial_sol: float
    final_sol: float
    pnl_sol: float
    pnl_pct: float
    fees_earned_sol: float
    tx_costs_sol: float
    swap_tax_cost_sol: float
    max_drawdown_pct: float
    token_delta_pct: float
    rebalance_count: int
    ticks_held: int
    close_reason: str
    equity_curve: list[float]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def generate_regime_paths(seed: int = 42, steps: int = 180) -> dict[str, list[float]]:
    """Generate 5 deterministic 1-minute price paths (3 hours each) representing real Solana DLMM regimes."""
    paths: dict[str, list[float]] = {}

    # 1) Sideways Ping-Pong (SKYNET-like tight range +-2.5% mean reversion)
    rng = random.Random(seed + 1)
    p = 1.0
    arr = [p]
    for _ in range(steps):
        pull = (1.0 - p) * 0.28
        shock = rng.gauss(0.0, 0.0115)
        p = max(0.2, p * (1.0 + pull + shock))
        arr.append(round(p, 6))
    paths["sideways_pingpong"] = arr

    # 2) Post-Pump Volatile Chop (BROK-like wide oscillations +-8% around key level)
    rng = random.Random(seed + 2)
    p = 1.0
    arr = [p]
    for i in range(steps):
        wave = 0.014 * math.sin(i / 6.0)
        pull = (1.02 - p) * 0.16
        shock = rng.gauss(0.0, 0.022)
        p = max(0.2, p * (1.0 + wave + pull + shock))
        arr.append(round(p, 6))
    paths["post_pump_chop"] = arr

    # 3) Slow Bleed Downtrend (-25% grind with small dead-cat bounces)
    rng = random.Random(seed + 3)
    p = 1.0
    arr = [p]
    for _ in range(steps):
        shock = rng.gauss(-0.0017, 0.012)
        p = max(0.15, p * (1.0 + shock))
        arr.append(round(p, 6))
    paths["slow_bleed"] = arr

    # 4) Flash Dump / Rug Cascade (chop for 25m then sharp -45% cascade)
    rng = random.Random(seed + 4)
    p = 1.0
    arr = [p]
    for i in range(steps):
        if i < 25:
            shock = rng.gauss(0.0, 0.010)
        elif i < 75:
            shock = rng.gauss(-0.011, 0.014)
        else:
            shock = rng.gauss(-0.001, 0.010)
        p = max(0.10, p * (1.0 + shock))
        arr.append(round(p, 6))
    paths["flash_dump"] = arr

    # 5) Steady Uptrend with Pullbacks (+38% climb)
    rng = random.Random(seed + 5)
    p = 1.0
    arr = [p]
    for _ in range(steps):
        shock = rng.gauss(0.0020, 0.013)
        p = max(0.2, p * (1.0 + shock))
        arr.append(round(p, 6))
    paths["uptrend_pullbacks"] = arr

    return paths


def _price_to_bin(price: float, ref_price: float, bin_step_bps: int) -> int:
    if price <= 0 or ref_price <= 0 or bin_step_bps <= 0:
        return 0
    step = 1.0 + (bin_step_bps / 10_000.0)
    return int(math.floor(math.log(price / ref_price) / math.log(step)))


def simulate_path(
    prices: list[float],
    params: BacktestParams,
    *,
    regime: str = "custom",
    params_label: str = "default",
) -> BacktestResult:
    """Legacy synthetic price-only approximation, unsuitable for realized EV."""
    if not prices:
        raise ValueError("prices cannot be empty")

    entry_price = float(prices[0])
    step_frac = params.bin_step_bps / 10_000.0
    fee_rate = params.base_fee_pct / 100.0
    tax_rate = max(0.0, params.token_tax_pct) / 100.0
    exit_slip = max(0.0, params.exit_swap_slippage_pct) / 100.0
    n = max(1, int(params.bins))

    # Start in BID_SOL: [active - n .. active - 1]
    side = "BID_SOL"
    active_bin = 0
    lo_bin = -n
    hi_bin = -1

    principal_sol = float(params.initial_sol)
    principal_tok = 0.0
    pending_sol = 0.0
    pending_tok = 0.0
    banked_fees_sol = 0.0  # if compound_fees=False

    fees_earned_sol = 0.0
    tx_costs_sol = params.tx_fee_sol
    swap_tax_cost_sol = 0.0
    rebalance_count = 0
    consecutive_down = 0
    oor_ticks = 0

    peak_pnl_pct = 0.0
    peak_eq = params.initial_sol
    max_dd_pct = 0.0
    close_reason = "End of window"
    equity_curve: list[float] = [round(params.initial_sol, 5)]
    ticks_held = 0

    for idx in range(1, len(prices)):
        ticks_held = idx
        price = float(prices[idx])
        prev_bin = active_bin
        active_bin = _price_to_bin(price, entry_price, params.bin_step_bps)

        # 1) Simulate bin traversal & fee capture (zero lookahead: uses current tick only)
        if side == "BID_SOL" and principal_sol > 0:
            if active_bin <= lo_bin:
                # Full fill down through our BID range -> SOL converted to Token at range midpoint
                avg_fill_price = entry_price * ((1.0 + step_frac) ** ((lo_bin + hi_bin) / 2.0))
                fee_sol = principal_sol * fee_rate
                fees_earned_sol += fee_sol
                if params.compound_fees:
                    pending_sol += fee_sol
                else:
                    banked_fees_sol += fee_sol
                principal_tok += principal_sol / max(avg_fill_price, 1e-12)
                principal_sol = 0.0
            elif active_bin != prev_bin and lo_bin <= active_bin <= hi_bin:
                # Partial traversal inside multi-bin range
                frac = 1.0 / n
                fee_sol = principal_sol * fee_rate * frac * 0.5
                fees_earned_sol += fee_sol
                if params.compound_fees:
                    pending_sol += fee_sol
                else:
                    banked_fees_sol += fee_sol
        elif side == "ASK_TOKEN" and principal_tok > 0:
            if active_bin >= hi_bin:
                # Full fill up through our ASK range -> Token converted back to SOL at range midpoint
                avg_fill_price = entry_price * ((1.0 + step_frac) ** ((lo_bin + hi_bin) / 2.0))
                sol_out = principal_tok * avg_fill_price
                fee_sol = sol_out * fee_rate
                fees_earned_sol += fee_sol
                if params.compound_fees:
                    principal_sol += sol_out + fee_sol
                else:
                    principal_sol += sol_out
                    banked_fees_sol += fee_sol
                principal_tok = 0.0
            elif active_bin != prev_bin and lo_bin <= active_bin <= hi_bin:
                frac = 1.0 / n
                fee_sol = (principal_tok * price) * fee_rate * frac * 0.5
                fees_earned_sol += fee_sol
                if params.compound_fees:
                    pending_sol += fee_sol
                else:
                    banked_fees_sol += fee_sol

        # Mark-to-market equity in SOL
        eq = principal_sol + (principal_tok * price) + pending_sol + (pending_tok * price) + banked_fees_sol - tx_costs_sol
        pnl_sol = eq - params.initial_sol
        pnl_pct = (pnl_sol / params.initial_sol) * 100.0
        peak_pnl_pct = max(peak_pnl_pct, pnl_pct)
        if eq > peak_eq:
            peak_eq = eq
        dd = ((peak_eq - eq) / peak_eq) * 100.0 if peak_eq > 0 else 0.0
        max_dd_pct = max(max_dd_pct, dd)
        equity_curve.append(round(eq, 5))

        # 2) Check exit limits (SL / TSL / TP)
        should_close, why = evaluate_limits(
            pnl_pct=pnl_pct,
            peak_pnl_pct=peak_pnl_pct,
            take_profit_pct=params.take_profit_pct,
            stop_loss_pct=params.stop_loss_pct,
            trailing_stop_trigger_pct=params.tsl_trigger_pct,
            trailing_stop_drop_pct=params.tsl_drop_pct,
        )
        if should_close:
            close_reason = why
            break

        # 3) Check OOR rebalance condition
        oor_dir: str | None = None
        if side == "BID_SOL":
            if active_bin <= lo_bin:
                oor_dir = "TO_ASK"
            elif active_bin >= hi_bin + 2:
                oor_dir = "RECENTER_BID"
        else:
            if active_bin >= hi_bin:
                oor_dir = "TO_BID"
            elif active_bin <= lo_bin - 2:
                oor_dir = "RECENTER_ASK"

        if oor_dir is None:
            oor_ticks = 0
            continue

        oor_ticks += 1
        if oor_ticks < max(1, params.anti_wick_ticks):
            continue

        oor_ticks = 0
        rebalance_count += 1
        tx_costs_sol += params.tx_fee_sol

        if not params.zero_swap_rebalance:
            # Naive swap-on-rebalance: swaps any held token back to SOL (pays slippage + pool fee + token tax!)
            if principal_tok > 0:
                gross_sol = principal_tok * price
                friction = gross_sol * (exit_slip + tax_rate + fee_rate * 0.5)
                swap_tax_cost_sol += friction
                principal_sol = max(0.0, gross_sol - friction) + pending_sol
                principal_tok = 0.0
                pending_sol = 0.0
            else:
                principal_sol += pending_sol
                pending_sol = 0.0
            side = "BID_SOL"
            lo_bin = active_bin - n
            hi_bin = active_bin - 1
            if oor_dir in ("TO_ASK", "RECENTER_ASK"):
                consecutive_down += 1
            else:
                consecutive_down = 0
        else:
            # Zero-Swap Ping-Pong + Dual-Side Fee Stacking
            if oor_dir in ("TO_ASK", "RECENTER_ASK"):
                if oor_dir == "TO_ASK":
                    consecutive_down += 1
                principal_tok += pending_tok
                pending_tok = 0.0
                side = "ASK_TOKEN"
                lo_bin = active_bin + 1
                hi_bin = active_bin + n
            else:
                consecutive_down = 0
                principal_sol += pending_sol
                pending_sol = 0.0
                side = "BID_SOL"
                lo_bin = active_bin - n
                hi_bin = active_bin - 1

        # Anti-freefall circuit breaker
        if params.max_consecutive_down_flips is not None and consecutive_down >= params.max_consecutive_down_flips:
            close_reason = f"Anti-freefall cut ({consecutive_down} down-flips)"
            break

    # Final Close: if holding Token, pay realistic Jupiter exit slippage + Token-2022 transfer tax
    last_price = float(prices[ticks_held])
    tx_costs_sol += params.tx_fee_sol
    if principal_tok + pending_tok > 0:
        tok_val_sol = (principal_tok + pending_tok) * last_price
        exit_cost = tok_val_sol * (exit_slip + tax_rate)
        swap_tax_cost_sol += exit_cost
        final_sol = principal_sol + pending_sol + banked_fees_sol + max(0.0, tok_val_sol - exit_cost) - tx_costs_sol
    else:
        final_sol = principal_sol + pending_sol + banked_fees_sol - tx_costs_sol

    pnl_sol = final_sol - params.initial_sol
    pnl_pct = (pnl_sol / params.initial_sol) * 100.0
    tok_delta = ((last_price - entry_price) / entry_price) * 100.0

    # Downsample equity curve to <= 60 points for crisp SVG sparkline rendering
    stride = max(1, len(equity_curve) // 60)
    sampled_curve = equity_curve[::stride]
    if sampled_curve[-1] != equity_curve[-1]:
        sampled_curve.append(equity_curve[-1])

    return BacktestResult(
        regime=regime,
        params_label=params_label,
        initial_sol=round(params.initial_sol, 4),
        final_sol=round(final_sol, 4),
        pnl_sol=round(pnl_sol, 4),
        pnl_pct=round(pnl_pct, 2),
        fees_earned_sol=round(fees_earned_sol, 4),
        tx_costs_sol=round(tx_costs_sol, 5),
        swap_tax_cost_sol=round(swap_tax_cost_sol, 4),
        max_drawdown_pct=round(max_dd_pct, 2),
        token_delta_pct=round(tok_delta, 2),
        rebalance_count=rebalance_count,
        ticks_held=ticks_held,
        close_reason=close_reason,
        equity_curve=sampled_curve,
    )


def run_strategy_matrix(
    *,
    bin_step_bps: int = 100,
    base_fee_pct: float = 2.0,
    bins: int = 1,
    initial_sol: float = 1.0,
    token_tax_pct: float = 0.0,
    seed: int = 42,
) -> dict[str, Any]:
    """Compare 5 Open/Exit configurations across all 5 market regimes (25 runs total)."""
    paths = generate_regime_paths(seed=seed, steps=180)
    configs: list[tuple[str, BacktestParams]] = [
        (
            "Zero-Swap + Optimal Exit (TSL 4%@8%, SL -8%, Cut 4x)",
            BacktestParams(
                bin_step_bps=bin_step_bps, base_fee_pct=base_fee_pct, bins=bins,
                initial_sol=initial_sol, zero_swap_rebalance=True, compound_fees=True,
                anti_wick_ticks=2, max_consecutive_down_flips=4,
                take_profit_pct=25.0, stop_loss_pct=-8.0, tsl_trigger_pct=8.0, tsl_drop_pct=4.0,
                token_tax_pct=token_tax_pct,
            ),
        ),
        (
            "Zero-Swap + Wide Limits (TP 20%, SL -10%, TSL 5%@10%)",
            BacktestParams(
                bin_step_bps=bin_step_bps, base_fee_pct=base_fee_pct, bins=bins,
                initial_sol=initial_sol, zero_swap_rebalance=True, compound_fees=True,
                anti_wick_ticks=1, max_consecutive_down_flips=6,
                take_profit_pct=20.0, stop_loss_pct=-10.0, tsl_trigger_pct=10.0, tsl_drop_pct=5.0,
                token_tax_pct=token_tax_pct,
            ),
        ),
        (
            "Zero-Swap No Exit (Hold Full 3h)",
            BacktestParams(
                bin_step_bps=bin_step_bps, base_fee_pct=base_fee_pct, bins=bins,
                initial_sol=initial_sol, zero_swap_rebalance=True, compound_fees=True,
                anti_wick_ticks=1, max_consecutive_down_flips=None,
                take_profit_pct=None, stop_loss_pct=None, tsl_trigger_pct=None, tsl_drop_pct=None,
                token_tax_pct=token_tax_pct,
            ),
        ),
        (
            "Naive Swap-on-Rebalance (LP Bot Standard)",
            BacktestParams(
                bin_step_bps=bin_step_bps, base_fee_pct=base_fee_pct, bins=bins,
                initial_sol=initial_sol, zero_swap_rebalance=False, compound_fees=True,
                anti_wick_ticks=1, max_consecutive_down_flips=6,
                take_profit_pct=20.0, stop_loss_pct=-10.0, tsl_trigger_pct=10.0, tsl_drop_pct=5.0,
                token_tax_pct=token_tax_pct,
            ),
        ),
        (
            "Low-Fee Pool Trap (100bps / 0.5% Fee)",
            BacktestParams(
                bin_step_bps=100, base_fee_pct=0.5, bins=bins,
                initial_sol=initial_sol, zero_swap_rebalance=True, compound_fees=True,
                anti_wick_ticks=1, max_consecutive_down_flips=6,
                take_profit_pct=20.0, stop_loss_pct=-10.0, tsl_trigger_pct=10.0, tsl_drop_pct=5.0,
                token_tax_pct=token_tax_pct,
            ),
        ),
    ]

    summaries: list[dict[str, Any]] = []
    details: list[dict[str, Any]] = []

    for label, p in configs:
        runs = [simulate_path(series, p, regime=reg, params_label=label) for reg, series in paths.items()]
        avg_pnl = sum(r.pnl_pct for r in runs) / len(runs)
        total_sol = sum(r.pnl_sol for r in runs)
        worst_dd = max(r.max_drawdown_pct for r in runs)
        wins = sum(1 for r in runs if r.pnl_sol > 0)
        # LORO (Leave-One-Regime-Out) worst average PnL when dropping the single best regime
        sorted_pnls = sorted(r.pnl_pct for r in runs)
        loro_ex_best = sum(sorted_pnls[:-1]) / max(1, len(sorted_pnls) - 1)
        summaries.append(
            {
                "label": label,
                "win_regimes": f"{wins}/{len(runs)}",
                "avg_pnl_pct": round(avg_pnl, 2),
                "loro_ex_best_pct": round(loro_ex_best, 2),
                "total_pnl_sol": round(total_sol, 4),
                "avg_fees_sol": round(sum(r.fees_earned_sol for r in runs) / len(runs), 4),
                "avg_swap_tax_sol": round(sum(r.swap_tax_cost_sol for r in runs) / len(runs), 4),
                "worst_dd_pct": round(worst_dd, 2),
                "by_regime": {r.regime: r.pnl_pct for r in runs},
            }
        )
        if label == configs[0][0]:
            details = [r.to_dict() for r in runs]

    return {
        "model": "legacy_synthetic_gaussian",
        "synthetic": True,
        "inputs": {
            "bin_step_bps": bin_step_bps,
            "base_fee_pct": base_fee_pct,
            "bins": bins,
            "initial_sol": initial_sol,
            "token_tax_pct": token_tax_pct,
        },
        "summaries": summaries,
        "optimal_regime_runs": details,
    }

# Event replay uses the LP's side. Each row describes one filled bin, including
# its pre-swap liquidity, actual LP fees after protocol share and allocated costs.


def _amount(row, name, positive=False):
    n = float(row[name])
    if not math.isfinite(n) or n < 0 or (positive and not n):
        raise ValueError(name)
    return n


def _cycle(events):
    ordered = sorted(events, key=lambda e: (e["slot"], e["sequence"]))
    first = ordered[0]
    initial = _amount(first, "capital_sol", True)
    start = _amount(first, "decision_ts")
    mid = _amount(first, "start_mid", True)
    score = _amount(first, "signal")
    if _amount(first, "signal_ts") > start:
        raise ValueError("future signal")
    cash = peak = initial
    tokens = drawdown = fees = costs = lvr = 0.0
    locked = 0.0
    last = known = start
    seen = set()
    for e in ordered:
        key = (e["slot"], e["sequence"])
        ts = _amount(e, "ts")
        mark_ts = _amount(e, "markout_ts")
        if (key in seen or ts < last or mark_ts < ts or e["side"] not in ("buy", "sell")
                or not isinstance(e["bin_id"], int) or e["pool"] != first["pool"]):
            raise ValueError("event order or identity")
        seen.add(key)
        total = _amount(e, "bin_supply", True)
        share = _amount(e, "owned_supply", True) / total
        if share > 1:
            raise ValueError("share")
        price = _amount(e, "bin_price", True)
        quantity = _amount(e, "volume_token", True) * share
        signed = quantity if e["side"] == "buy" else -quantity
        fee = share * (_amount(e, "base_fee_sol") + _amount(e, "variable_fee_sol"))
        cost = sum(_amount(e, k) for k in ("gas_sol", "priority_sol", "slippage_sol", "tax_sol"))
        locked += _amount(e, "rent_paid_sol") - _amount(e, "rent_refund_sol")
        if locked < -1e-9 or (e.get("terminal") and e is not ordered[-1]):
            raise ValueError("inconsistent cycle or rent")
        # Rent is carried separately until refunded. Include its net cost at settlement.
        fees += fee
        costs += cost
        cash += fee - signed * price
        tokens += signed
        if tokens < -1e-9 or cash < -1e-9:
            raise ValueError("insufficient inventory")
        mark = _amount(e, "markout_price", True)
        lvr += signed * (price - mark)
        # Markouts are later labels. Only the contemporaneous mid drives this curve.
        eq = cash + tokens * _amount(e, "mid", True) - costs
        peak = max(peak, eq)
        drawdown = max(drawdown, 100 * (1 - eq / peak))
        known = max(known, mark_ts)
        last = ts
    if last <= start or ordered[-1].get("terminal") is not True:
        raise ValueError("incomplete cycle")
    # Mark remaining inventory once. LVR attribution overlaps realized inventory PnL.
    end = _amount(ordered[-1], "mid", True)
    costs += locked
    net = cash + tokens * end - initial - costs
    drawdown = max(drawdown, 100 * (1 - (initial + net) / peak))
    return dict(mint=first["token_mint"], pool=first["pool"], start=start, end=last,
                known=known, hours=(last-start)/3600, signal=score, net_sol=net,
                fees_sol=fees, costs_sol=costs, markout_loss_sol=lvr, drawdown_pct=drawdown,
                hold_sol=initial * (end/mid-1), no_trade_sol=0.0)


def replay_tape(events):
    """Snapshot-only tapes and malformed/incomplete cycles never earn synthetic PnL."""
    groups = defaultdict(list)
    rejected = []
    snapshots = 0
    sources = set()
    for e in events:
        if not isinstance(e, dict) or e.get("kind") != "swap":
            snapshots += 1
            continue
        if not all(e.get(k) and isinstance(e[k], str) for k in ("token_mint", "cycle_id", "pool")):
            rejected.append("missing identity")
            continue
        sources.add(bool(e.get("synthetic")))
        groups[e["token_mint"], e["cycle_id"]].append(e)
    if len(sources) > 1:
        raise ValueError("Cannot mix synthetic and observed swaps")
    cycles = []
    for group in groups.values():
        try:
            cycles.append(_cycle(group))
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            rejected.append(str(exc))
    return {"synthetic": True in sources, "status": "scored" if cycles else "unscorable", "cycles": sorted(cycles, key=lambda c: c["start"]),
            "unscorable": rejected, "non_swap_rows": snapshots}


def _percentile(values, p):
    return sorted(values)[max(0, math.ceil(len(values)*p)-1)]


def _metrics(rows):
    if not rows:
        return {"status": "unscorable", "count": 0}
    def rates(sample):
        total = sum(c["net_sol"] for c in sample)
        return total / len(sample), total / sum(c["hours"] for c in sample)

    clusters = defaultdict(list)
    for c in rows:
        clusters[c["mint"], int(c["start"] // 86400)].append(c)
    blocks = list(clusters.values())
    bounds = [None, None]
    if len(blocks) >= 2:
        rng = random.Random(42)
        draws = [rates([c for block in rng.choices(blocks, k=len(blocks)) for c in block])
                 for _ in range(500)]
        bounds = [[_percentile(values, p) for p in (0.025, 0.975)] for values in zip(*draws)]
    ev, hourly = rates(rows)
    dd = [c["drawdown_pct"] for c in rows]
    return dict(status="scored", count=len(rows), clusters=len(blocks), net_ev_cycle_sol=ev,
                net_ev_hour_sol=hourly, cycle_ci95=bounds[0], hour_ci95=bounds[1],
                p95_drawdown_pct=_percentile(dd, .95), p99_drawdown_pct=_percentile(dd, .99),
                hold_ev_cycle_sol=mean(c["hold_sol"] for c in rows), no_trade_ev_cycle_sol=0.0)


def validate_tape(events, window_sec=86400):
    """Expanding walk-forward folds and nested mint holdouts with purged labels."""
    if not math.isfinite(window_sec) or window_sec <= 0:
        raise ValueError("window_sec")
    report = replay_tape(events)
    rows = report.pop("cycles")
    report["all_cycles"] = _metrics(rows)
    if not rows:
        return report
    windows = defaultdict(list)
    origin = rows[0]["start"]
    for row in rows:
        windows[int((row["start"] - origin) // window_sec)].append(row)

    def evaluate(held=None):
        predictions = []
        folds = []
        for index, candidates in sorted(windows.items()):
            cutoff = origin + index * window_sec
            train = [r for r in rows if r["known"] < cutoff and r["mint"] != held]
            test = [r for r in candidates if held is None or r["mint"] == held]
            if not train or not test:
                continue
            # Fixed policy: screen at the median signal of prior resolved observations.
            threshold = _percentile([r["signal"] for r in train], .5)
            selected = [r for r in test if r["signal"] >= threshold]
            predictions.extend(selected)
            folds.append(dict(cutoff=cutoff, train_mints=sorted({r["mint"] for r in train}),
                              trained_through=max(r["known"] for r in train), threshold=threshold,
                              test_count=len(test), selected=len(selected), metrics=_metrics(selected)))
        return {"folds": folds, **_metrics(predictions)}

    report["walk_forward"] = evaluate()
    report["loto"] = {m: evaluate(m) for m in sorted({c["mint"] for c in rows})}
    report["validation_status"] = ("scored" if report["walk_forward"]["count"]
                                   and all(f["count"] for f in report["loto"].values()) else "unscorable")
    return report


def stress_tape(seed=42, cycles=120):
    """Synthetic sensitivity only. Toxic bursts couple jumps, dilution and landing delay."""
    rng = random.Random(seed)
    toxic = False
    rows = []
    for i in range(cycles):
        toxic = rng.random() < (.75 if toxic else .12)
        jump = min(.9, (rng.paretovariate(1.7) - 1) * (.08 if toxic else .005))
        latency = rng.uniform(1.5, 4) if toxic else rng.uniform(.4, 1.5)
        crowd = rng.uniform(2, 8) if toxic else rng.uniform(1, 2)
        ts = 3600 * i
        entry = 1.0
        mark = entry * (1 - jump - .002 * latency)
        for leg in (0, 1):
            price = mark if leg else entry
            at = ts + latency + 60 * leg
            rows.append(dict(kind="swap", synthetic=True, pool=f"P{i%5}", token_mint=f"M{i%5}",
                             cycle_id=str(i), slot=i*1000 + leg*150, sequence=0, bin_id=-leg,
                             decision_ts=ts, signal_ts=ts, signal=1/crowd, ts=at, capital_sol=1,
                             start_mid=entry, mid=price, markout_price=mark, markout_ts=at+10,
                             bin_price=price, volume_token=1, bin_supply=crowd, owned_supply=1,
                             base_fee_sol=.01*price, variable_fee_sol=(.005 if toxic else 0)*price,
                             gas_sol=.000005, priority_sol=.00001*latency, tax_sol=0,
                             slippage_sol=.001*latency if leg else 0, rent_paid_sol=.0419 if not leg else 0,
                             rent_refund_sol=.0419 if leg else 0, side="sell" if leg else "buy",
                             terminal=bool(leg), latency_sec=latency, toxic=toxic))
    return rows

def main():
    """Offline analysis of explicit JSONL paths or a separate synthetic stress run."""
    import argparse
    import json

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("files", nargs="*")
    parser.add_argument("--stress", action="store_true")
    parser.add_argument("--window-sec", type=int, default=86400)
    args = parser.parse_args()
    if bool(args.files) == args.stress:
        parser.error("Provide JSONL paths or --stress")

    def events():
        for path in args.files:
            with open(path, encoding="utf-8") as stream:
                for line in stream:
                    if line.strip():
                        yield json.loads(line)

    print(json.dumps(validate_tape(stress_tape() if args.stress else events(), args.window_sec),
                     indent=2, allow_nan=False))


if __name__ == "__main__":
    main()

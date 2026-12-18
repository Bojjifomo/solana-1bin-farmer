"""Pure 1-bin Meteora DLMM mathematics (zero I/O, deterministic, unit-tested).

Core formulas distilled from active-bin LP mechanics:
  1. Fee / Bin-Step Ratio = base_fee_bps / bin_step_bps
     >= 1.0x gives break-even buffer per bin crossing; >= 2.0x (e.g. 100 bps / 2% fee)
     yields ~2:1 positive EV per single-bin ping-pong cycle.
  2. Active-Bin Hourly Yield % = base_fee_pct * (vol_1h_usd / active_bin_tvl_usd)
     Total pool TVL hides thin active bins; active-bin TVL determines actual fee share.
  3. Zero-Swap Dual-Side Compounding:
     - BID (SOL below price): deposits principal_sol + accrued_fee_sol + pending_topup_sol
     - ASK (Token above price): deposits principal_tok + accrued_fee_tok
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BinEdgeMetrics:
    fee_binstep_ratio: float
    ev_edge_pct_per_cross: float
    est_active_bin_tvl_usd: float
    near_bin3_tvl_usd: float
    near_bin5_tvl_usd: float
    turnover_5m: float
    turnover_1h: float
    est_yield_5m_pct: float
    est_yield_1h_pct: float
    il_breakeven_min: float
    il_breakeven_grade: str  # "FAST" | "MOD" | "SLOW"
    your_share_pct: float
    crowding_ratio: float
    score: float
    tier: str  # "A+" | "A" | "B" | "SKIP"


def fee_binstep_ratio(base_fee_pct: float, bin_step_bps: int) -> float:
    """Return ratio of base fee (in bps) to bin step (in bps). E.g. 2% fee / 100 bps = 2.0."""
    if bin_step_bps <= 0 or base_fee_pct <= 0:
        return 0.0
    return (base_fee_pct * 100.0) / float(bin_step_bps)


def ev_edge_per_cross_pct(base_fee_pct: float, bin_step_bps: int) -> float:
    """Approximate net edge (%) on a single full-bin fill.
    Worst-case LVR on crossing 1 bin is ~0.5x to 1.0x bin_step; we use conservative 0.75x bin_step."""
    step_pct = max(0.0, float(bin_step_bps)) / 100.0
    return base_fee_pct - (0.75 * step_pct)


def estimate_active_bin_tvl_usd(
    pool_tvl_usd: float,
    onchain_active_bin_sol_eq: float | None = None,
    sol_price_usd: float = 150.0,
) -> float:
    """Use real on-chain active bin TVL when available; otherwise conservative 4% of total pool TVL."""
    if onchain_active_bin_sol_eq is not None and onchain_active_bin_sol_eq > 0:
        return onchain_active_bin_sol_eq * max(1.0, sol_price_usd)
    return max(200.0, pool_tvl_usd * 0.04)


def estimate_near_bin_tvl_usd(
    pool_tvl_usd: float,
    onchain_near_sol_eq: float | None = None,
    sol_price_usd: float = 150.0,
    fallback_fraction: float = 0.16,
) -> float:
    """Near-bin TVL (±3 bins = 7 bins, or ±5 bins = 11 bins).
    Our real competition for short-range 1-bin LP is ONLY liquidity in nearby bins, not full pool TVL."""
    if onchain_near_sol_eq is not None and onchain_near_sol_eq > 0:
        return onchain_near_sol_eq * max(1.0, sol_price_usd)
    return max(500.0, pool_tvl_usd * fallback_fraction)


def classify_entry_setup(
    *,
    vol_5m_usd: float,
    vol_1h_usd: float,
    price_change_5m_pct: float,
    price_change_1h_pct: float,
) -> str:
    """Classify chart/volume entry regime from the proven 1-bin playbook:
      - PUMP_SPIKE: strong upward move + 5m volume acceleration
      - POST_PUMP_SIDEWAYS: controlled chop/consolidation with sustained volume
      - FREEFALL: sharp dump — avoid entry
      - NEUTRAL: waiting for volume or tighter range
    """
    vol_accel = (vol_5m_usd * 12.0) / max(vol_1h_usd, 1.0)
    if price_change_1h_pct <= -18.0 or price_change_5m_pct <= -6.0:
        return "FREEFALL"
    if price_change_1h_pct >= 8.0 and vol_accel >= 1.35:
        return "PUMP_SPIKE"
    if -8.0 <= price_change_1h_pct <= 20.0 and -3.0 <= price_change_5m_pct <= 4.0 and vol_5m_usd >= 1500:
        return "POST_PUMP_SIDEWAYS"
    return "NEUTRAL"


def compute_1bin_metrics(
    *,
    base_fee_pct: float,
    bin_step_bps: int,
    pool_tvl_usd: float,
    vol_5m_usd: float,
    vol_1h_usd: float,
    mcap_usd: float,
    start_sol: float = 1.0,
    sol_price_usd: float = 150.0,
    onchain_active_bin_sol_eq: float | None = None,
    onchain_near3_sol_eq: float | None = None,
    onchain_near5_sol_eq: float | None = None,
    crowding_ratio: float = 1.0,
    tax_pct: float = 0.0,
    price_change_5m_pct: float = 0.0,
    price_change_1h_pct: float = 0.0,
    has_cheaper_pool: bool = False,
) -> BinEdgeMetrics:
    ratio = fee_binstep_ratio(base_fee_pct, bin_step_bps)
    edge = ev_edge_per_cross_pct(base_fee_pct, bin_step_bps)
    active_tvl = estimate_active_bin_tvl_usd(pool_tvl_usd, onchain_active_bin_sol_eq, sol_price_usd)
    near3_tvl = estimate_near_bin_tvl_usd(pool_tvl_usd, onchain_near3_sol_eq, sol_price_usd, fallback_fraction=0.16)
    near5_tvl = estimate_near_bin_tvl_usd(pool_tvl_usd, onchain_near5_sol_eq, sol_price_usd, fallback_fraction=0.25)

    your_usd = max(0.0, start_sol) * max(1.0, sol_price_usd)
    # Competition denominator = Near-Bin ±3 TVL + our deployed SOL (not total pool TVL!)
    comp_tvl = near3_tvl + your_usd
    share = (your_usd / comp_tvl) * 100.0 if comp_tvl > 0 else 0.0

    # Short-range swaps concentrate across the ±3 near-bin zone (~80% of pool volume)
    turn_5m = (vol_5m_usd * 0.80) / comp_tvl if comp_tvl > 0 else 0.0
    turn_1h = (vol_1h_usd * 0.80) / comp_tvl if comp_tvl > 0 else 0.0
    y5m = base_fee_pct * turn_5m
    y1h = base_fee_pct * turn_1h

    # IL Breakeven Time (minutes) to cover 1-bin OOR drawdown (~bin_step_pct)
    step_pct = max(0.1, float(bin_step_bps) / 100.0)
    if y5m > 0.005:
        il_be_min = (step_pct / y5m) * 5.0
    elif y1h > 0.01:
        il_be_min = (step_pct / y1h) * 60.0
    else:
        il_be_min = 999.0
    il_be_min = round(min(999.0, il_be_min), 1)
    il_grade = "FAST" if il_be_min <= 10.0 else "MOD" if il_be_min <= 25.0 else "SLOW"

    # Composite 0..100 score emphasizing >=2.0x ratio + Near-Bin Yield + Fast IL Breakeven + Fee Monopoly
    score = 0.0
    # 1) Fee / BinStep ratio (max 35 pts; 97-campaign study showed >=2.0x drives 80% of net profit)
    if ratio >= 2.0:
        score += 35.0
    elif ratio >= 1.8:
        score += 26.0
    elif ratio >= 1.5:
        score += 18.0
    elif ratio >= 1.0:
        score += 8.0

    # 2) Est. 1h Near-Bin Yield (max 30 pts)
    score += min(30.0, y1h * 2.5)

    # 3) IL Breakeven Speed (max 20 pts — faster cover = lower OOR risk)
    if il_be_min <= 5.0:
        score += 20.0
    elif il_be_min <= 10.0:
        score += 15.0
    elif il_be_min <= 20.0:
        score += 8.0
    elif il_be_min > 40.0:
        score -= 8.0

    # 4) Market Cap sweet spot ~$1M - $3M (optimal ~$2M) (max 10 pts)
    if 800_000 <= mcap_usd <= 3_500_000:
        score += 10.0
    elif 400_000 <= mcap_usd <= 10_000_000:
        score += 6.0

    # 5) Entry regime bonus/penalty (max 5 pts)
    setup = classify_entry_setup(
        vol_5m_usd=vol_5m_usd,
        vol_1h_usd=vol_1h_usd,
        price_change_5m_pct=price_change_5m_pct,
        price_change_1h_pct=price_change_1h_pct,
    )
    if setup in ("PUMP_SPIKE", "POST_PUMP_SIDEWAYS"):
        score += 5.0
    elif setup == "FREEFALL":
        score -= 18.0

    # Penalties: competing lower-fee pool (breaks Jupiter routing monopoly!), crowding, high tax
    if has_cheaper_pool:
        score -= 25.0
    if crowding_ratio > 4.0:
        score -= min(18.0, (crowding_ratio - 4.0) * 4.0)
    if tax_pct >= 3.0:
        score -= 15.0
    elif tax_pct > 0.0:
        score -= 3.0

    score = max(0.0, min(100.0, round(score, 1)))
    if ratio >= 2.0 and not has_cheaper_pool and il_be_min <= 15.0 and score >= 75:
        tier = "A+"
    elif ratio >= 1.5 and score >= 60:
        tier = "A"
    elif ratio >= 1.0 and score >= 45:
        tier = "B"
    else:
        tier = "SKIP"

    return BinEdgeMetrics(
        fee_binstep_ratio=round(ratio, 2),
        ev_edge_pct_per_cross=round(edge, 3),
        est_active_bin_tvl_usd=round(active_tvl, 2),
        near_bin3_tvl_usd=round(near3_tvl, 2),
        near_bin5_tvl_usd=round(near5_tvl, 2),
        turnover_5m=round(turn_5m, 3),
        turnover_1h=round(turn_1h, 3),
        est_yield_5m_pct=round(y5m, 3),
        est_yield_1h_pct=round(y1h, 2),
        il_breakeven_min=il_be_min,
        il_breakeven_grade=il_grade,
        your_share_pct=round(share, 2),
        crowding_ratio=round(crowding_ratio, 2),
        score=score,
        tier=tier,
    )


def compute_range_pct(bins: int, bin_step_bps: int) -> float:
    """Return total % width of `bins` consecutive bins at `bin_step_bps`."""
    if bins <= 0 or bin_step_bps <= 0:
        return 0.0
    step = bin_step_bps / 10_000.0
    return round(((1.0 + step) ** bins - 1.0) * 100.0, 2)


def evaluate_limits(
    *,
    pnl_pct: float,
    peak_pnl_pct: float,
    take_profit_pct: float | None,
    stop_loss_pct: float | None,
    trailing_stop_trigger_pct: float | None,
    trailing_stop_drop_pct: float | None,
) -> tuple[bool, str]:
    """Evaluate TP, SL, and Trailing Stop (TSL). Returns (should_close, reason)."""
    if take_profit_pct is not None and take_profit_pct > 0 and pnl_pct >= take_profit_pct:
        return True, f"TP hit ({pnl_pct:+.2f}% >= +{take_profit_pct:.1f}%)"
    if stop_loss_pct is not None and stop_loss_pct < 0 and pnl_pct <= stop_loss_pct:
        return True, f"SL hit ({pnl_pct:+.2f}% <= {stop_loss_pct:.1f}%)"
    if (
        trailing_stop_trigger_pct is not None
        and trailing_stop_drop_pct is not None
        and trailing_stop_trigger_pct > 0
        and trailing_stop_drop_pct > 0
        and peak_pnl_pct >= trailing_stop_trigger_pct
    ):
        floor = peak_pnl_pct - trailing_stop_drop_pct
        if pnl_pct <= floor:
            return (
                True,
                f"TSL hit (peak {peak_pnl_pct:+.2f}%, now {pnl_pct:+.2f}% <= {floor:+.2f}%)",
            )
    return False, ""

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


TREND_GATE_OFF = -99.0
TREND_EMA_FAST_BARS = 12
TREND_EMA_SLOW_BARS = 36
TREND_PULL_HYSTERESIS_PCT = 0.25


def ema_step(prev: float | None, price: float, period: int) -> float:
    """Single causal EMA update step."""
    if prev is None or period <= 1:
        return float(price)
    k = 2.0 / (period + 1)
    return float(price) * k + float(prev) * (1.0 - k)


def dual_ema_trend_pct(ema_fast: float | None, ema_slow: float | None) -> float | None:
    """Percent spread between fast and slow EMA; positive in uptrends, negative in bleeds/dumps."""
    if ema_fast is None or ema_slow is None or ema_slow <= 0.0:
        return None
    return 100.0 * (ema_fast - ema_slow) / ema_slow


def trend_gate_allows_entry(trend_pct: float | None, min_trend_pct: float | None) -> bool:
    """Allow opening a new BID_SOL position only when trend meets threshold (<= -99 disables gate)."""
    if min_trend_pct is None or min_trend_pct <= TREND_GATE_OFF:
        return True
    if trend_pct is None:
        return False
    return trend_pct >= min_trend_pct


def trend_gate_should_pull_bid(
    trend_pct: float | None,
    min_trend_pct: float | None,
    *,
    hysteresis_pct: float = TREND_PULL_HYSTERESIS_PCT,
) -> bool:
    """Pull an unfilled resting SOL bid when trend breaks below threshold minus hysteresis."""
    if min_trend_pct is None or min_trend_pct <= TREND_GATE_OFF:
        return False
    if trend_pct is None:
        return False
    return trend_pct < (min_trend_pct - hysteresis_pct)


SUPERTREND_PERIOD = 10


def supertrend_step(
    state: dict | None,
    high: float,
    low: float,
    close: float,
    *,
    period: int = SUPERTREND_PERIOD,
    mult: float = 3.0,
) -> dict:
    """Single causal Wilder-ATR SuperTrend step (no future-bar ATR seed)."""
    h, lo, c = float(high), float(low), float(close)
    p = max(1, int(period))
    if state is None:
        tr = max(0.0, h - lo)
        hl2 = (h + lo) / 2.0
        return {
            "count": 1,
            "tr_sum": tr,
            "atr": tr,
            "upper": hl2 + mult * tr,
            "lower": hl2 - mult * tr,
            "prev_close": c,
            "dir": "BULL",
        }
    prev_c = float(state["prev_close"])
    tr = max(h - lo, abs(h - prev_c), abs(lo - prev_c))
    count = int(state["count"]) + 1
    if count <= p:
        tr_sum = float(state["tr_sum"]) + tr
        atr = tr_sum / count
    else:
        tr_sum = float(state["tr_sum"])
        atr = (float(state["atr"]) * (p - 1) + tr) / p
    hl2 = (h + lo) / 2.0
    basic_u = hl2 + mult * atr
    basic_l = hl2 - mult * atr
    prev_u = float(state["upper"])
    prev_l = float(state["lower"])
    upper = basic_u if (basic_u < prev_u or prev_c > prev_u) else prev_u
    lower = basic_l if (basic_l > prev_l or prev_c < prev_l) else prev_l
    if state["dir"] == "BULL":
        direction = "BEAR" if c < lower else "BULL"
    else:
        direction = "BULL" if c > upper else "BEAR"
    return {
        "count": count,
        "tr_sum": tr_sum,
        "atr": atr,
        "upper": upper,
        "lower": lower,
        "prev_close": c,
        "dir": direction,
    }


def supertrend_allows_entry(is_bull: bool | None, supertrend_mult: float | None) -> bool:
    """Allow opening a new BID_SOL position only when SuperTrend is BULL (<= 0 disables)."""
    if supertrend_mult is None or supertrend_mult <= 0.0:
        return True
    if is_bull is None:
        return False
    return bool(is_bull)


def supertrend_should_exit(is_bull: bool | None, supertrend_mult: float | None) -> bool:
    """Exit any open position immediately when SuperTrend flips to BEAR (<= 0 disables)."""
    if supertrend_mult is None or supertrend_mult <= 0.0:
        return False
    if is_bull is None:
        return False
    return not bool(is_bull)


def microstructure(pool, dex, chain, cfg, capital, now):
    """Compute observed features and a one-hour sensitivity at the proposed SOL size."""
    import math

    def number(value):
        try:
            n = float(value)
            return n if math.isfinite(n) and n >= 0 else None
        except (ValueError, TypeError):
            return None

    settings = cfg.get("microstructure", {})
    farmer = cfg.get("farmer", {})
    reasons = []
    verified = bool(chain.get("ok") and chain.get("pool") == pool["pool"]
                    and chain.get("tokenMint") == pool["token_mint"]
                    and chain.get("binStep") == pool["bin_step_bps"])
    chain = chain if verified else {}
    sign = -1 if chain.get("solIsX") else 1
    bins = {sign * b["offset"]: b for b in chain.get("bins", [])
            if isinstance(b, dict) and isinstance(b.get("offset"), int)}
    target, w2, w3 = [number(bins.get(i, {}).get("totalSolEq")) for i in (-1, -2, -3)]
    active = number(bins.get(0, {}).get("totalSolEq"))
    sol = number(bins.get(0, {}).get("solAmt"))
    wall = (w2 + w3) / target if target and w2 is not None and w3 is not None else None
    skew = 100 * sol / active if active and sol is not None and sol <= active else None
    air = None if wall is None else wall < 1 or min(w2, w3) < target * 0.1
    if wall is None or skew is None:
        reasons.append("Unverified or incomplete bin depth")
    if air:
        reasons.append("Air pocket below bid")
    if skew is not None and skew < 10:
        reasons.append("Active SOL depleted")

    base = number(chain.get("baseFeePct"))
    effective = number(chain.get("effectiveFeePct"))
    accumulator = number(chain.get("volatilityAccumulator"))
    variable = None
    source = "unknown"
    if base is not None and effective is not None and base <= effective <= 10:
        variable, source = effective - base, "sdk_estimate"
    elif accumulator is not None and base is not None and number(chain.get("variableFeeControl")) is not None:
        # SDK integer ceiling in 1e-9 fee units, capped at 10%. Raw snapshot before decay.
        numerator = int(chain["variableFeeControl"]) * (int(accumulator) * chain["binStep"]) ** 2
        effective = min(10, base + ((numerator + 10**11 - 1) // 10**11) / 10**7)
        variable, source = effective - base, "accumulator_estimate"
    else:
        effective = None
        reasons.append("Variable fee unknown")
    if base is not None and abs(base - pool["base_fee_pct"]) > 0.01:
        reasons.append("Base fee disagreement")

    flow = dex.get("pool_flow", {}).get(pool["pool"], {})
    buys, sells, vol = [number(flow.get(k)) for k in ("buys", "sells", "volume")]
    total = number(dex.get("agg_vol_5m"))
    symmetry = average = concentration = toxicity = None
    if buys is not None and sells is not None and buys + sells and vol and total and vol <= total:
        symmetry = 1 - abs(buys - sells) / (buys + sells)
        average = vol / (buys + sells)
        concentration = vol / total
        # Heuristic only. A few large, directional trades and more alternative routes raise risk.
        toxicity = round(100 * (0.6 * (1 - symmetry) + 0.25 * min(1, average / 1000)
                                + 0.15 * (1 - concentration)), 2)
        if toxicity >= settings.get("max_toxicity", 75):
            reasons.append("Toxic flow proxy")
    else:
        reasons.append("Missing pool flow")

    stamps = [number(t) for t in (chain.get("observedAt"), dex.get("observed_at"), pool.get("observed_at"))]
    oldest = min(stamps) if all(stamps) and max(stamps) <= now + 5.0 else None
    age = max(0.0, now - oldest) if oldest else None
    if age is None or age > settings.get("max_age_sec", 120):
        reasons.append("Stale or missing timestamps")
    mid = number(chain.get("activePrice"))
    ref = number(dex.get("price_usd"))
    usd = number(pool.get("observed_sol_usd"))
    price = (1 / mid if sign < 0 else mid) if mid else None
    gap = 100 * abs(price * usd / ref - 1) if price and ref and usd else None
    if gap is None or gap > settings.get("max_disagreement_pct", 4):
        reasons.append("Missing or divergent reference price")

    # One hour, one open, one two-leg rebalance and one close plus possible exit.
    rent = settings.get("rent_reserve_sol", 0.0419)
    fixed = (5 * settings.get("base_network_sol", 0.000005)
             + 4 * farmer.get("meteora_priority_fee_sol", 0.00001)
             + farmer.get("jupiter_priority_fee_sol", 0.00001)
             + rent * settings.get("rent_carry_apr_pct", 10) / 100 / 8760)
    protocol = number(chain.get("protocolFeePct"))
    minimum = net = None
    share = capital / (target + capital) if target and capital > 0 else None
    if share and effective is not None and protocol is not None and protocol <= 100 and usd:
        turnover = pool["vol_1h_usd"] * settings.get("target_volume_fraction", 0.08) / usd
        edge = (effective * (1 - protocol / 100) / 100 - settings.get("adverse_markout_bps", 75) / 10000)
        exit_cost = settings.get("exit_fraction", 0.25) * farmer.get("jupiter_slippage_pct", 3) / 100
        # Solve turnover*edge*x/(target+x) - exit_cost*x - fixed >= 0.
        b = turnover * edge - exit_cost * target - fixed
        disc = b*b - 4 * exit_cost * fixed * target
        if b > 0 and disc >= 0:
            minimum = max(0.01, 2 * fixed * target / (b + math.sqrt(disc)))
        net = (turnover * edge * share - exit_cost * capital - fixed) * 100 / capital
    if minimum is None or capital < minimum or net <= 0:
        reasons.append("Size uneconomic or cost inputs missing")

    return dict(variable_fee_pct=variable, effective_fee_pct=effective, fee_source=source,
                onchain_base_fee_pct=base, protocol_fee_pct=protocol, volatility_accumulator=accumulator,
                variable_fee_control=chain.get("variableFeeControl"), decay_period=chain.get("decayPeriod"),
                filter_period=chain.get("filterPeriod"), support_wall_ratio=wall, air_pocket_risk=air,
                bin0_sol_share_pct=skew, depletion_risk=None if skew is None else skew < 10,
                flow_symmetry=symmetry, avg_swap_usd=average, route_share=concentration,
                toxicity_score=toxicity, buys_5m=buys, sells_5m=sells, source_gap_pct=gap,
                data_age_sec=age, oldest_observation=oldest, price_sol=price, slot=chain.get("slot"),
                slot_end=chain.get("slotEnd"), bin_share_pct=share * 100 if share else None,
                size_sol=capital, active_tvl_sol=active, min_viable_sol=minimum, modeled_net_ev_hr_pct=net,
                fixed_cost_sol=fixed, rent_reserve_sol=rent, refusal_reasons=reasons,
                confidence="partial" if reasons else "observed", depth_verified=verified and skew is not None)

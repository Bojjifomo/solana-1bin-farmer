"""Stdlib-only Technical Analysis Engine for 1-Bin Solana DLMM entry timing.

Computes on Meteora 5m/15m OHLCV candles:
  - SuperTrend(10, 3): trend direction & distance to SuperTrend support band
  - EMA-20: distance to dynamic support
  - Volatility Compression: detects post-pump sideways consolidation (ideal ping-pong zone)
  - Volume Spike Ratio: recent 3-bar volume vs 20-bar baseline
"""
from __future__ import annotations

from typing import Any

from . import api


def _f(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def ema(values: list[float], period: int = 20) -> list[float]:
    if not values:
        return []
    k = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def supertrend(candles: list[dict], period: int = 10, mult: float = 3.0) -> tuple[str, float]:
    """Return (direction 'BULL'|'BEAR', current SuperTrend band value)."""
    if len(candles) < 4:
        close = _f(candles[-1].get("close")) if candles else 0.0
        return "NEUTRAL", close

    highs = [_f(c.get("high") or c.get("close")) for c in candles]
    lows = [_f(c.get("low") or c.get("close")) for c in candles]
    closes = [_f(c.get("close")) for c in candles]

    trs: list[float] = [highs[0] - lows[0]]
    for i in range(1, len(candles)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)

    # Wilder-style ATR
    atrs: list[float] = []
    p = min(period, len(trs))
    seed = sum(trs[:p]) / max(1, p)
    for i, tr in enumerate(trs):
        if i < p:
            atrs.append(seed)
        else:
            atrs.append((atrs[-1] * (p - 1) + tr) / p)

    upper = [0.0] * len(candles)
    lower = [0.0] * len(candles)
    direction = ["BULL"] * len(candles)

    for i in range(len(candles)):
        hl2 = (highs[i] + lows[i]) / 2.0
        basic_u = hl2 + mult * atrs[i]
        basic_l = hl2 - mult * atrs[i]
        if i == 0:
            upper[i], lower[i] = basic_u, basic_l
            continue
        upper[i] = basic_u if (basic_u < upper[i - 1] or closes[i - 1] > upper[i - 1]) else upper[i - 1]
        lower[i] = basic_l if (basic_l > lower[i - 1] or closes[i - 1] < lower[i - 1]) else lower[i - 1]
        if direction[i - 1] == "BULL":
            direction[i] = "BEAR" if closes[i] < lower[i] else "BULL"
        else:
            direction[i] = "BULL" if closes[i] > upper[i] else "BEAR"

    d = direction[-1]
    band = lower[-1] if d == "BULL" else upper[-1]
    return d, band


def analyze_candles(candles: list[dict]) -> dict[str, Any]:
    """Analyze OHLCV candles and emit a 1-bin TA signal & pass boolean."""
    if len(candles) < 8:
        return {
            "ta_signal": "NEUTRAL",
            "ta_pass": False,
            "supertrend_dir": "NEUTRAL",
            "dist_to_supertrend_pct": 0.0,
            "dist_to_ema20_pct": 0.0,
            "vol_spike_ratio": 1.0,
            "is_sideways_compressed": False,
            "ta_summary": "insufficient candles",
        }

    closes = [_f(c.get("close")) for c in candles]
    highs = [_f(c.get("high") or c.get("close")) for c in candles]
    lows = [_f(c.get("low") or c.get("close")) for c in candles]
    vols = [_f(c.get("volume") or c.get("volume_usd")) for c in candles]
    last = closes[-1] if closes[-1] > 0 else 1e-12

    st_dir, st_band = supertrend(candles, period=10, mult=3.0)
    ema20 = ema(closes, period=min(20, len(closes)))[-1]

    dist_st = ((last - st_band) / last) * 100.0
    dist_ema = ((last - ema20) / last) * 100.0

    # Volume spike: avg of last 3 bars vs prior baseline
    recent_vol = sum(vols[-3:]) / 3.0
    base_slice = vols[-23:-3] if len(vols) >= 10 else vols[:-3]
    base_vol = (sum(base_slice) / max(1, len(base_slice))) if base_slice else recent_vol
    vol_spike = recent_vol / base_vol if base_vol > 0 else 1.0

    # Volatility compression (sideways ping-pong after a move)
    recent_rng = (max(highs[-6:]) - min(lows[-6:])) / last * 100.0
    prior_slice_h = highs[-24:-6] if len(highs) >= 14 else highs[:-6]
    prior_slice_l = lows[-24:-6] if len(lows) >= 14 else lows[:-6]
    prior_rng = ((max(prior_slice_h) - min(prior_slice_l)) / last * 100.0) if prior_slice_h else recent_rng
    is_compressed = recent_rng <= 4.5 and (prior_rng >= recent_rng * 1.3 or recent_rng <= 3.0)

    # Recent 6-bar directional drop (freefall detector) + 15m/1h/from-high metrics
    chg_6 = ((last - closes[-6]) / max(closes[-6], 1e-12)) * 100.0
    p_15m = closes[max(0, len(closes) - 4)]
    p_1h = closes[max(0, len(closes) - 13)]
    hi_2h = max(highs[-24:]) if highs else last
    chg_15m = ((last - p_15m) / max(p_15m, 1e-12)) * 100.0
    chg_1h = ((last - p_1h) / max(p_1h, 1e-12)) * 100.0
    from_high_pct = ((last - hi_2h) / max(hi_2h, 1e-12)) * 100.0

    if chg_6 <= -10.0 and st_dir == "BEAR":
        sig, passed = "FREEFALL", False
        summary = f"BEAR freefall ({chg_6:+.1f}%/30m)"
    elif st_dir == "BULL" and 0.0 <= dist_st <= 4.0 and vol_spike >= 1.1:
        sig, passed = "IDEAL_SUPPORT", True
        summary = f"SuperTrend BULL support (+{dist_st:.1f}%), vol {vol_spike:.1f}x"
    elif vol_spike >= 1.6 and chg_6 >= 3.0:
        sig, passed = "PUMP_VOLUME", True
        summary = f"Volume spike {vol_spike:.1f}x ({chg_6:+.1f}%)"
    elif is_compressed and chg_6 >= -4.0 and vol_spike >= 0.7:
        sig, passed = "POST_PUMP_SIDEWAYS", True
        summary = f"Sideways range {recent_rng:.1f}% (EMA {dist_ema:+.1f}%)"
    else:
        sig, passed = "NEUTRAL", False
        summary = f"ST {st_dir} · EMA {dist_ema:+.1f}% · vol {vol_spike:.1f}x"

    return {
        "ta_signal": sig,
        "ta_pass": passed,
        "supertrend_dir": st_dir,
        "dist_to_supertrend_pct": round(dist_st, 2),
        "dist_to_ema20_pct": round(dist_ema, 2),
        "vol_spike_ratio": round(vol_spike, 2),
        "is_sideways_compressed": is_compressed,
        "chg_15m_pct": round(chg_15m, 2),
        "chg_1h_pct": round(chg_1h, 2),
        "from_high_pct": round(from_high_pct, 2),
        "ta_summary": summary,
    }


def classify_entry_trigger(
    *,
    fee_binstep_ratio: float,
    base_fee_pct: float,
    has_cheaper_pool: bool,
    il_breakeven_min: float,
    vol_5m_usd: float,
    vol_spike_ratio: float,
    chg_15m_pct: float,
    chg_1h_pct: float,
    from_high_pct: float,
    age_hours: float | None,
    ta_signal: str,
    passes_gates: bool,
) -> dict[str, Any]:
    """Classify strict Entry Trigger (TRIGGER_A | TRIGGER_B | TRIGGER_C | NONE)
    and Hard Bans (Larangan Keras) distilled from 97 real 1-bin wallet campaigns.

    Hard Bans ALWAYS override triggers. Returns trigger='NONE' if nothing is compelling.
    """
    bans: list[dict[str, str]] = []

    # Larangan Keras #1: Volume spike MERAH / Dump (LEAN -0.43 SOL trap)
    if (chg_15m_pct <= -5.0 and chg_1h_pct <= -8.0) or ta_signal == "FREEFALL":
        bans.append({
            "code": "BAN_RED_SPIKE",
            "label": "RED SPIKE DUMP",
            "reason": f"15m {chg_15m_pct:+.1f}% / 1h {chg_1h_pct:+.1f}% (jangan tangkap pisau jatuh)",
        })

    # Larangan Keras #2: Parabolic di pool terlalu baru (<30m) + volume nanggung (TA / Blanda trap)
    if age_hours is not None and age_hours < 0.5 and (chg_15m_pct >= 50.0 or chg_1h_pct >= 80.0) and vol_5m_usd < 8000:
        bans.append({
            "code": "BAN_PARABOLIC_NEW",
            "label": "PARABOLIC NEW",
            "reason": f"Pool {age_hours*60:.0f}m, 15m {chg_15m_pct:+.0f}%, vol 5m ${vol_5m_usd:,.0f} (< $8k)",
        })

    # Larangan Keras #3: Sudah ada pool fee lebih murah (monopoli routing hancur)
    if has_cheaper_pool:
        bans.append({
            "code": "BAN_CHEAPER_POOL",
            "label": "CHEAPER POOL",
            "reason": "Ada sibling pool fee lebih murah (>= $10k TVL) — volume tersedot Jupiter",
        })

    # Larangan Keras #4: Fee/BinStep ratio terlalu tipis (<1.8x rugi di 97-campaign study)
    if fee_binstep_ratio < 1.8:
        bans.append({
            "code": "BAN_LOW_RATIO",
            "label": "RATIO < 1.8x",
            "reason": f"Ratio {fee_binstep_ratio:.2f}x terlalu tipis untuk tutup LVR",
        })

    if bans or not passes_gates or il_breakeven_min > 15.0:
        return {
            "entry_trigger": "NONE",
            "trigger_label": "",
            "trigger_reason": "",
            "hard_bans": bans,
        }

    # TRIGGER C: Early High-Fee Monopoly (100/5%, WR 80% — QUOTA / Pikku)
    if base_fee_pct >= 4.0 and fee_binstep_ratio >= 3.5 and il_breakeven_min <= 12.0 and -3.0 <= chg_15m_pct <= 20.0:
        return {
            "entry_trigger": "TRIGGER_C",
            "trigger_label": "TRIGGER C · 5% MONOPOLY",
            "trigger_reason": f"Fee {base_fee_pct:.1f}% ({fee_binstep_ratio:.1f}x), IL cover {il_breakeven_min:.1f}m, no cheaper pool",
            "hard_bans": [],
        }

    # TRIGGER A: Volume Ignition + First Pullback (MRNA +3.16 / BROK +0.73)
    if (
        (chg_15m_pct >= 6.0 or chg_1h_pct >= 15.0)
        and (vol_5m_usd >= 8000 or vol_spike_ratio >= 3.0)
        and (-25.0 <= from_high_pct <= -5.0)
    ):
        return {
            "entry_trigger": "TRIGGER_A",
            "trigger_label": "TRIGGER A · VOL IGNITION",
            "trigger_reason": f"Vol 5m ${vol_5m_usd:,.0f} ({vol_spike_ratio:.1f}x), pullback {from_high_pct:.1f}% dari high",
            "hard_bans": [],
        }

    # TRIGGER B: Post-Pump Drop + High-Vol Bounce / Sideways (RTM +1.48 / SKYNET early)
    if (
        (-70.0 <= from_high_pct <= -15.0)
        and vol_5m_usd >= 5000
        and (-2.5 <= chg_15m_pct <= 25.0)
    ):
        return {
            "entry_trigger": "TRIGGER_B",
            "trigger_label": "TRIGGER B · POST-PUMP BOUNCE",
            "trigger_reason": f"Drop {from_high_pct:.1f}% lalu mulai hijau/sideways ({chg_15m_pct:+.1f}%), vol ${vol_5m_usd:,.0f}/5m",
            "hard_bans": [],
        }

    # Nothing genuinely compelling -> stay silent (NONE)
    return {
        "entry_trigger": "NONE",
        "trigger_label": "",
        "trigger_reason": "",
        "hard_bans": [],
    }


def analyze_pool(pool_address: str, *, timeframe: str = "5m") -> dict[str, Any]:
    candles = api.get_ohlcv(pool_address, timeframe=timeframe, hours=4)
    return analyze_candles(candles)

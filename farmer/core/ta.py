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

    # Recent 6-bar directional drop (freefall detector)
    chg_6 = ((last - closes[-6]) / max(closes[-6], 1e-12)) * 100.0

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
        "ta_summary": summary,
    }


def analyze_pool(pool_address: str, *, timeframe: str = "5m") -> dict[str, Any]:
    candles = api.get_ohlcv(pool_address, timeframe=timeframe, hours=4)
    return analyze_candles(candles)

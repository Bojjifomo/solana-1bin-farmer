"""Active-Bin Opportunity Screener, Market Regime Classifier, and Auto-Spawn Guardrails."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from .recorder import TapeRecorder

from . import api, node_bridge, ta
from .math1bin import classify_entry_setup, compute_1bin_metrics, microstructure

SOL_MINT = api.SOL_MINT


def _f(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _nested_f(obj: dict, path: tuple[str, ...], default: float = 0.0) -> float:
    cur: Any = obj
    for key in path:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(key)
    return _f(cur, default)


def parse_meteora_pool(raw: dict) -> dict[str, Any]:
    """Normalize Meteora DLMM API pool object across schema variations."""
    tx = raw.get("token_x") or {}
    ty = raw.get("token_y") or {}
    x_mint = str(raw.get("token_x_mint") or tx.get("address") or "")
    y_mint = str(raw.get("token_y_mint") or ty.get("address") or "")
    sol_is_x = x_mint == SOL_MINT
    tok = ty if sol_is_x else tx
    tok_mint = y_mint if sol_is_x else x_mint
    name = str(raw.get("name") or "")
    sym = str(tok.get("symbol") or "").strip()
    if not sym and "-" in name:
        parts = [p.strip() for p in name.split("-")]
        sym = next((p for p in parts if p.upper() != "SOL"), parts[0])
    sym = sym or tok_mint[:6]

    cfg = raw.get("pool_config") or {}
    bin_step = int(_f(raw.get("bin_step") or cfg.get("bin_step") or 0))
    base_fee_pct = _f(raw.get("base_fee_percentage") or cfg.get("base_fee_pct") or 0)
    tvl_usd = _f(raw.get("tvl") or raw.get("liquidity") or 0)

    vol = raw.get("volume") or {}
    fees = raw.get("fees") or {}
    vol_5m = _f(vol.get("5m") or vol.get("m5") or raw.get("trade_volume_5m")) or (_f(vol.get("30m")) / 6.0)
    vol_1h = _f(vol.get("1h") or vol.get("h1") or raw.get("trade_volume_1h"))
    vol_6h = _f(vol.get("6h") or vol.get("h6") or raw.get("trade_volume_6h")) or (_f(vol.get("4h")) * 1.5)
    vol_24h = _f(vol.get("24h") or vol.get("h24") or raw.get("trade_volume_24h"))

    fee_5m = _f(fees.get("5m") or fees.get("m5")) or (_f(fees.get("30m")) / 6.0) or (vol_5m * base_fee_pct / 100.0)
    fee_1h = _f(fees.get("1h") or fees.get("h1")) or (vol_1h * base_fee_pct / 100.0)
    fee_6h = _f(fees.get("6h") or fees.get("h6")) or (_f(fees.get("4h")) * 1.5) or (vol_6h * base_fee_pct / 100.0)
    fee_24h = _f(fees.get("24h") or fees.get("h24") or raw.get("fees_24h")) or (vol_24h * base_fee_pct / 100.0)

    mcap_usd = _f(tok.get("market_cap") or raw.get("market_cap") or 0)
    holders = int(_f(tok.get("holders") or raw.get("holders") or 0))
    sol_price = _f((tx if sol_is_x else ty).get("price") or 150.0, 150.0)
    tok_price = _f(tok.get("price") or raw.get("current_price") or 0)
    if sol_price <= 1.0:
        sol_price = 150.0

    return {
        "pool": str(raw.get("address") or ""),
        "symbol": sym,
        "token_mint": tok_mint,
        "sol_is_x": sol_is_x,
        "bin_step_bps": bin_step,
        "base_fee_pct": round(base_fee_pct, 3),
        "tvl_usd": round(tvl_usd, 2),
        "mcap_usd": round(mcap_usd, 2),
        "holders": holders,
        "observed_at": time.time(),
        "observed_sol_usd": _f((tx if sol_is_x else ty).get("price")),
        "sol_price_usd": sol_price,
        "token_price_usd": tok_price,
        "vol_5m_usd": round(vol_5m, 2),
        "vol_1h_usd": round(vol_1h, 2),
        "vol_6h_usd": round(vol_6h, 2),
        "vol_24h_usd": round(vol_24h, 2),
        "fees_5m_usd": round(fee_5m, 2),
        "fees_1h_usd": round(fee_1h, 2),
        "fees_6h_usd": round(fee_6h, 2),
        "fees_24h_usd": round(fee_24h, 2),
    }


def classify_regime(rows: list[dict[str, Any]]) -> dict[str, str]:
    """Compute global LP market regime strip (Yield, Activity, Trend)."""
    if not rows:
        return {"yield": "Low", "activity": "Low", "trend": "Flat"}
    top = rows[:12]
    avg_y1h = sum(float(r.get("est_yield_1h_pct") or 0) for r in top) / len(top)
    avg_vol1h = sum(float(r.get("vol_1h_usd") or 0) for r in top) / len(top)
    avg_chg1h = sum(float(r.get("price_change_1h") or 0) for r in top) / len(top)

    y_lbl = "High" if avg_y1h >= 8.0 else "Medium" if avg_y1h >= 3.0 else "Low"
    a_lbl = "High" if avg_vol1h >= 80_000 else "Medium" if avg_vol1h >= 20_000 else "Low"
    t_lbl = "Rising" if avg_chg1h >= 4.0 else "Falling" if avg_chg1h <= -4.0 else "Choppy"
    return {"yield": y_lbl, "activity": a_lbl, "trend": t_lbl}


def _estimated_depth_bins(near5_tvl_usd: float, sol_price_usd: float) -> list[dict[str, Any]]:
    """Build a realistic 11-bin (-5..+5) estimated depth curve when on-chain SDK inspection is unavailable."""
    total_sol = max(3.0, near5_tvl_usd / max(1.0, sol_price_usd))
    weights = [0.06, 0.08, 0.10, 0.11, 0.12, 0.14, 0.12, 0.10, 0.08, 0.05, 0.04]
    out: list[dict[str, Any]] = []
    for idx, off in enumerate(range(-5, 6)):
        sol_eq = round(total_sol * weights[idx], 2)
        out.append(
            {
                "binId": off,
                "offset": off,
                "isActive": off == 0,
                "solAmt": sol_eq if off < 0 else (round(sol_eq * 0.5, 2) if off == 0 else 0.0),
                "tokAmt": 0.0 if off < 0 else (round(sol_eq * 0.5, 2) if off == 0 else sol_eq),
                "totalSolEq": sol_eq,
            }
        )
    return out


def evaluate_pool(
    parsed: dict[str, Any],
    cfg: dict[str, Any],
    *,
    dex: dict[str, Any] | None = None,
    rug: dict[str, Any] | None = None,
    onchain: dict[str, Any] | None = None,
    ta_info: dict[str, Any] | None = None,
    siblings: list[dict[str, Any]] | None = None,
    start_sol: float = 1.0,
    sample: bool = False,
) -> dict[str, Any]:
    dex = dex or {}
    rug = rug or {}
    onchain = onchain or {}
    ta_info = ta_info or {}
    scfg = cfg.get("screener") or {}

    mcap = float(dex.get("mcap_usd") or parsed.get("mcap_usd") or 0)
    vol_5m = float(parsed.get("vol_5m_usd") or 0)
    vol_1h = float(parsed.get("vol_1h_usd") or 0)
    vol_6h = float(parsed.get("vol_6h_usd") or 0)
    vol_24h = float(parsed.get("vol_24h_usd") or 0)
    tvl = float(parsed.get("tvl_usd") or 0)
    sol_price = float(parsed.get("sol_price_usd") or 150.0)
    chg_1h = float(dex.get("price_change_1h") or 0)
    chg_5m = float(dex.get("price_change_5m") or 0)
    verified_tax = (rug.get("verified") is True and rug.get("is_token_2022") is False
                    and rug.get("tax_pct") == 0)
    tax_pct = 0.0 if verified_tax else None
    is_2022 = rug.get("is_token_2022")

    # Competing lower-fee pool check (Jupiter routes volume to cheaper liquid pools!)
    cheaper_tvl_min = float(scfg.get("cheaper_pool_tvl_threshold_usd", 10_000))
    my_fee = float(parsed["base_fee_pct"])
    cheaper_sibs = [
        s for s in (siblings or [])
        if s["pool"] != parsed["pool"]
        and float(s["base_fee_pct"]) < my_fee - 0.05
        and float(s["tvl_usd"]) >= cheaper_tvl_min
    ]
    has_cheaper_pool = len(cheaper_sibs) > 0
    cheapest_sibling_fee = min((float(s["base_fee_pct"]) for s in cheaper_sibs), default=None)

    entry_setup = classify_entry_setup(
        vol_5m_usd=vol_5m,
        vol_1h_usd=vol_1h,
        price_change_5m_pct=chg_5m,
        price_change_1h_pct=chg_1h,
    )

    signals = microstructure(parsed, dex, onchain, cfg, start_sol, time.time())
    if not signals["depth_verified"]:
        onchain = {}
    if not verified_tax:
        signals.update(modeled_net_ev_hr_pct=None, min_viable_sol=None, confidence="partial")
    onchain_sol_eq = onchain.get("activeBinSolEq") if onchain.get("ok") else None
    onchain_near3 = onchain.get("nearBin3SolEq") if onchain.get("ok") else None
    onchain_near5 = onchain.get("nearBin5SolEq") if onchain.get("ok") else None
    crowding = float(onchain.get("crowdingRatio") or 1.0) if onchain.get("ok") else 1.0

    m = compute_1bin_metrics(
        base_fee_pct=my_fee,
        bin_step_bps=int(parsed["bin_step_bps"]),
        pool_tvl_usd=tvl,
        vol_5m_usd=vol_5m,
        vol_1h_usd=vol_1h,
        mcap_usd=mcap,
        start_sol=start_sol,
        sol_price_usd=sol_price,
        onchain_active_bin_sol_eq=onchain_sol_eq,
        onchain_near3_sol_eq=onchain_near3,
        onchain_near5_sol_eq=onchain_near5,
        crowding_ratio=crowding,
        tax_pct=float(rug.get("tax_pct") or 0.0) if verified_tax else (float(rug.get("tax_pct") or 0.0) if rug.get("tax_pct") is not None else 0.0),
        price_change_5m_pct=chg_5m,
        price_change_1h_pct=chg_1h,
        has_cheaper_pool=has_cheaper_pool,
    )

    bins_depth = onchain.get("bins") if (onchain.get("ok") and onchain.get("bins")) else _estimated_depth_bins(m.near_bin5_tvl_usd, sol_price)
    ta_signal = ta_info.get("ta_signal") or entry_setup
    ta_pass = bool(ta_info["ta_pass"]) if "ta_pass" in ta_info else (entry_setup in ("PUMP_SPIKE", "POST_PUMP_SIDEWAYS"))
    ta_summary = ta_info.get("ta_summary") or entry_setup.replace("_", " ").title()

    # Core asymmetrical fee-edge gates (separate from live-only telemetry verification)
    eff_fee_pct = signals.get("effective_fee_pct")
    eff_ratio = (
        round((float(eff_fee_pct) * 100.0) / float(parsed["bin_step_bps"]), 2)
        if eff_fee_pct is not None and int(parsed["bin_step_bps"]) > 0
        else m.fee_binstep_ratio
    )
    min_ratio_cfg = float(scfg.get("min_fee_binstep_ratio", 1.8))
    asym_blocks: list[str] = []
    if max(m.fee_binstep_ratio, eff_ratio) < min_ratio_cfg:
        asym_blocks.append(f"ratio {m.fee_binstep_ratio:.2f}x < {min_ratio_cfg}x")
    if scfg.get("require_fee_monopoly", True) and has_cheaper_pool:
        asym_blocks.append(f"cheaper pool ({cheapest_sibling_fee:.2f}%)")
    if entry_setup == "FREEFALL" or ta_signal == "FREEFALL":
        asym_blocks.append("freefall dump")
    if my_fee < float(scfg.get("min_base_fee_pct", 1.0)):
        asym_blocks.append(f"fee {my_fee:.2f}% low")
    if int(parsed["bin_step_bps"]) > int(scfg.get("max_bin_step_bps", 150)):
        asym_blocks.append(f"bin {parsed['bin_step_bps']}bps wide")
    if mcap > 0 and mcap < float(scfg.get("min_mcap_usd", 400_000)):
        asym_blocks.append("MC low")
    if mcap > float(scfg.get("max_mcap_usd", 25_000_000)):
        asym_blocks.append("MC high")
    if tvl < float(scfg.get("min_tvl_usd", 15_000)):
        asym_blocks.append("TVL low")
    if vol_1h < float(scfg.get("min_vol_1h_usd", 8_000)):
        asym_blocks.append("Vol 1h low")
    if m.crowding_ratio > float(scfg.get("max_crowding_ratio", 6.0)):
        asym_blocks.append("crowded active bin")
    if m.il_breakeven_min > float(scfg.get("max_asym_il_breakeven_min", 25.0)):
        asym_blocks.append(f"IL cover {m.il_breakeven_min:.0f}m slow")

    # Live-execution strict fail-closed gates (includes microstructure & verified tax)
    reasons = [] if sample else list(signals["refusal_reasons"])
    if not verified_tax:
        reasons.append("Unknown transfer tax or unsupported token program")
    for note in asym_blocks:
        if note not in reasons:
            reasons.append(note)

    created_ms = int(dex.get("created_ms") or 0)
    age_hours = round(max(0.0, (time.time() * 1000 - created_ms) / 3_600_000), 1) if created_ms > 0 else None

    chg_15m = float(ta_info.get("chg_15m_pct") if "chg_15m_pct" in ta_info else chg_5m * 2.0)
    chg_1h_eff = float(ta_info.get("chg_1h_pct") if "chg_1h_pct" in ta_info else chg_1h)
    from_high = float(ta_info.get("from_high_pct") if "from_high_pct" in ta_info else (-10.0 if vol_5m >= 8000 else -2.0))
    vol_spike = float(ta_info.get("vol_spike_ratio") if "vol_spike_ratio" in ta_info else ((vol_5m * 12.0) / max(vol_1h, 1.0)))

    asym_pass = len(asym_blocks) == 0
    trig = ta.classify_entry_trigger(
        fee_binstep_ratio=max(m.fee_binstep_ratio, eff_ratio),
        base_fee_pct=my_fee,
        has_cheaper_pool=has_cheaper_pool,
        il_breakeven_min=m.il_breakeven_min,
        vol_5m_usd=vol_5m,
        vol_spike_ratio=vol_spike,
        chg_15m_pct=chg_15m,
        chg_1h_pct=chg_1h_eff,
        from_high_pct=from_high,
        age_hours=age_hours,
        ta_signal=ta_signal,
        passes_gates=asym_pass,
    )
    if trig["hard_bans"]:
        asym_pass = False

    # LP-Terminal verdict: OPEN (green) | CAREFUL (amber) | WAIT (red) | SKIP (muted)
    live_only_issues = [r for r in reasons if r not in asym_blocks]
    if asym_pass and not trig["hard_bans"]:
        if m.il_breakeven_min <= 12.0 and (len(reasons) == 0 or sample or max(m.fee_binstep_ratio, eff_ratio) >= 2.0):
            verdict = "OPEN"
            verdict_summary = (
                trig["trigger_label"]
                if trig["entry_trigger"] != "NONE"
                else f"Asymmetrical {max(m.fee_binstep_ratio, eff_ratio):.2f}x · IL cover {m.il_breakeven_min:.1f}m"
            )
        else:
            verdict = "CAREFUL"
            verdict_summary = f"Edge {max(m.fee_binstep_ratio, eff_ratio):.2f}x · IL {m.il_breakeven_min:.1f}m"
    elif max(m.fee_binstep_ratio, eff_ratio) < 1.5 or vol_1h < 4000 or tvl < 15000:
        verdict = "SKIP"
        verdict_summary = asym_blocks[0] if asym_blocks else "Low edge"
    elif trig["hard_bans"]:
        verdict = "WAIT"
        verdict_summary = trig["hard_bans"][0]["label"]
    else:
        verdict = "WAIT"
        verdict_summary = asym_blocks[0] if asym_blocks else "Wait for setup"

    # LP-Terminal ✓ / ⚠ / ✗ checklist for instant 2-second comprehension
    checklist: list[dict[str, str]] = []
    if max(m.fee_binstep_ratio, eff_ratio) >= min_ratio_cfg:
        fee_txt = f"{eff_fee_pct:.2f}% eff" if eff_fee_pct is not None else f"{my_fee:.2f}% base"
        checklist.append({"kind": "ok", "text": f"Asymmetrical fee edge {max(m.fee_binstep_ratio, eff_ratio):.2f}x ({parsed['bin_step_bps']} bps / {fee_txt})"})
    else:
        checklist.append({"kind": "bad", "text": f"Fee/BinStep {m.fee_binstep_ratio:.2f}x di bawah minimal {min_ratio_cfg}x"})

    if not has_cheaper_pool:
        checklist.append({"kind": "ok", "text": "Fee Monopoly (belum ada pool lebih murah >= $10k TVL)"})
    else:
        checklist.append({"kind": "bad", "text": f"Ada pool kompetitor lebih murah ({cheapest_sibling_fee:.2f}%)"})

    if m.il_breakeven_min <= 12.0:
        checklist.append({"kind": "ok", "text": f"IL Breakeven cepat: {m.il_breakeven_min:.1f} menit ({m.est_yield_1h_pct:.1f}%/jam di ±3 bin)"})
    elif m.il_breakeven_min <= 25.0:
        checklist.append({"kind": "warn", "text": f"IL Breakeven moderat: {m.il_breakeven_min:.1f} menit ({m.est_yield_1h_pct:.1f}%/jam)"})
    else:
        checklist.append({"kind": "bad", "text": f"IL Breakeven lambat ({m.il_breakeven_min:.0f}m) — volume terlalu tipis vs near-bin TVL"})

    for ban in trig["hard_bans"]:
        checklist.append({"kind": "bad", "text": f"Larangan keras: {ban['label']} — {ban['reason']}"})

    if not verified_tax and not sample:
        checklist.append({"kind": "warn", "text": "Transfer tax belum terverifikasi (Paper OK · cek token sebelum Live)"})
    elif live_only_issues and not sample:
        checklist.append({"kind": "warn", "text": f"Live preflight: {' · '.join(live_only_issues[:2])}"})

    return {
        **parsed,
        **signals,
        "refusal_reasons": reasons,
        "asym_pass": asym_pass,
        "asym_blocks": asym_blocks,
        "verdict": verdict,
        "verdict_summary": verdict_summary,
        "checklist": checklist,
        "effective_ratio": eff_ratio,
        "sample": sample,
        "crowding_exit": False,
        "mcap_usd": round(mcap, 2),
        "age_hours": age_hours,
        "image_url": dex.get("image_url") or "",
        "agg_vol_5m_usd": round(float(dex.get("agg_vol_5m") or vol_5m), 2),
        "agg_vol_1h_usd": round(float(dex.get("agg_vol_1h") or vol_1h), 2),
        "agg_vol_6h_usd": round(float(dex.get("agg_vol_6h") or vol_6h), 2),
        "agg_vol_24h_usd": round(float(dex.get("agg_vol_24h") or vol_24h), 2),
        "vol_tvl_5m_pct": round((vol_5m / tvl * 100.0) if tvl > 0 else 0.0, 2),
        "vol_tvl_1h_pct": round((vol_1h / tvl * 100.0) if tvl > 0 else 0.0, 1),
        "vol_tvl_6h_pct": round((vol_6h / tvl * 100.0) if tvl > 0 else 0.0, 1),
        "vol_tvl_24h_pct": round((vol_24h / tvl * 100.0) if tvl > 0 else 0.0, 1),
        "price_change_5m": round(chg_5m, 2),
        "price_change_1h": round(chg_1h_eff, 2),
        "tax_verified": verified_tax,
        "tax_pct": tax_pct,
        "is_token_2022": is_2022,
        "has_cheaper_pool": has_cheaper_pool,
        "fee_monopoly": not has_cheaper_pool,
        "cheapest_sibling_fee_pct": cheapest_sibling_fee,
        "entry_setup": entry_setup,
        "ta_signal": ta_signal,
        "ta_pass": ta_pass,
        "ta_summary": ta_summary,
        "entry_trigger": trig["entry_trigger"],
        "trigger_label": trig["trigger_label"],
        "trigger_reason": trig["trigger_reason"],
        "hard_bans": trig["hard_bans"],
        "onchain_verified": bool(onchain.get("ok")),
        "active_bin_id": onchain.get("activeBinId"),
        "bins_depth": bins_depth,
        "fee_binstep_ratio": m.fee_binstep_ratio,
        "ev_edge_pct_per_cross": m.ev_edge_pct_per_cross,
        "est_active_bin_tvl_usd": m.est_active_bin_tvl_usd,
        "near_bin3_tvl_usd": m.near_bin3_tvl_usd,
        "near_bin5_tvl_usd": m.near_bin5_tvl_usd,
        "turnover_5m": m.turnover_5m,
        "turnover_1h": m.turnover_1h,
        "est_yield_5m_pct": m.est_yield_5m_pct,
        "est_yield_1h_pct": m.est_yield_1h_pct,
        "il_breakeven_min": m.il_breakeven_min,
        "il_breakeven_grade": m.il_breakeven_grade,
        "your_share_pct": m.your_share_pct,
        "crowding_ratio": m.crowding_ratio,
        "score": m.score,
        "tier": m.tier,
        "passes_gates": len(reasons) == 0,
        "gate_notes": reasons,
    }


def sample_offline_pools() -> list[dict[str, Any]]:
    """Deterministic offline fixtures modeled on real 1-bin Meteora DLMM pools for offline/demo/test mode."""
    return [
        {
            "address": "SkyNetPool111111111111111111111111111111111",
            "name": "SKYNET-SOL",
            "token_x_mint": "SkyNetMint111111111111111111111111111111111",
            "token_y_mint": SOL_MINT,
            "token_x": {"symbol": "SKYNET", "market_cap": 2_100_000, "holders": 5500, "price": 0.00202},
            "token_y": {"symbol": "SOL", "price": 150.0},
            "bin_step": 100,
            "base_fee_percentage": 2.0,
            "tvl": 120_000,
            "volume": {"5m": 8700, "1h": 43300, "6h": 187000, "24h": 506000},
            "fees": {"5m": 174, "1h": 866, "6h": 3740, "24h": 10120},
        },
        {
            "address": "BrokPool22222222222222222222222222222222222",
            "name": "BROK-SOL",
            "token_x_mint": "BrokMint22222222222222222222222222222222222",
            "token_y_mint": SOL_MINT,
            "token_x": {"symbol": "BROK", "market_cap": 1_450_000, "holders": 3100, "price": 0.00145},
            "token_y": {"symbol": "SOL", "price": 150.0},
            "bin_step": 80,
            "base_fee_percentage": 2.0,
            "tvl": 76_000,
            "volume": {"5m": 18400, "1h": 92000, "6h": 240000, "24h": 620000},
            "fees": {"5m": 368, "1h": 1840, "6h": 4800, "24h": 12400},
        },
        {
            "address": "LauraPool3333333333333333333333333333333333",
            "name": "LAURA-SOL",
            "token_x_mint": "LauraMint3333333333333333333333333333333333",
            "token_y_mint": SOL_MINT,
            "token_x": {"symbol": "LAURA", "market_cap": 1_700_000, "holders": 2600, "price": 0.0017},
            "token_y": {"symbol": "SOL", "price": 150.0},
            "bin_step": 100,
            "base_fee_percentage": 2.0,
            "tvl": 71_000,
            "volume": {"5m": 3100, "1h": 19200, "6h": 62000, "24h": 148000},
            "fees": {"5m": 62, "1h": 384, "6h": 1240, "24h": 2960},
        },
        {
            "address": "PinoPool44444444444444444444444444444444444",
            "name": "PINO-SOL",
            "token_x_mint": "PinoMint44444444444444444444444444444444444",
            "token_y_mint": SOL_MINT,
            "token_x": {"symbol": "PINO", "market_cap": 2_700_000, "holders": 3800, "price": 0.0027},
            "token_y": {"symbol": "SOL", "price": 150.0},
            "bin_step": 125,
            "base_fee_percentage": 2.5,
            "tvl": 157_000,
            "volume": {"5m": 2400, "1h": 14200, "6h": 49000, "24h": 234000},
            "fees": {"5m": 60, "1h": 355, "6h": 1225, "24h": 5850},
        },
        {
            "address": "EtchyPool5555555555555555555555555555555555",
            "name": "ETCHY-SOL",
            "token_x_mint": "EtchyMint5555555555555555555555555555555555",
            "token_y_mint": SOL_MINT,
            "token_x": {"symbol": "ETCHY", "market_cap": 4_500_000, "holders": 5900, "price": 0.0045},
            "token_y": {"symbol": "SOL", "price": 150.0},
            "bin_step": 100,
            "base_fee_percentage": 0.8,
            "tvl": 70_100,
            "volume": {"5m": 4200, "1h": 24000, "6h": 88000, "24h": 312000},
            "fees": {"5m": 33.6, "1h": 192, "6h": 704, "24h": 2496},
        },
    ]


class ActiveBinScreener:
    def __init__(self, data_dir=None):
        self.recorder = TapeRecorder(data_dir or Path(__file__).resolve().parents[2] / "data")
        self._observations = {}
        self.last_scan_at: int = 0
        self.last_rows: list[dict[str, Any]] = []
        self.last_regime: dict[str, str] = {"yield": "Low", "activity": "Low", "trend": "Choppy"}
        self.last_error: str | None = None
        self.source: str = "idle"
        self._alert_sent_at: dict[str, float] = {}

    def live_candidate(self, pool, capital, cfg):
        """Reprice the requested size and recheck timestamps, including queued auto-spawns."""
        if self.source != "live-meteora" or pool not in self._observations:
            raise ValueError("Fresh on-chain scan required")
        row = evaluate_pool(cfg=cfg, start_sol=capital, **self._observations[pool])
        if not row["passes_gates"]:
            raise ValueError(", ".join(row["gate_notes"]))
        return row

    def scan(self, cfg: dict[str, Any], *, inspect_onchain: bool = False) -> dict[str, Any]:
        offline = os.environ.get("FARMER_OFFLINE") == "1"
        start_sol = float((cfg.get("farmer") or {}).get("default_start_sol") or 0.5)
        scfg = cfg.get("screener") or {}
        raw_pools: list[dict] = []
        dex_map: dict[str, dict] = {}
        self.last_error = None
        observations = {}

        if offline:
            raw_pools = sample_offline_pools()
            self.source = "offline-sample"
        else:
            try:
                raw_pools = api.list_sol_pools(page_size=75)
                self.source = "live-meteora"
            except Exception as exc:
                self.last_error = str(exc)
                raw_pools = sample_offline_pools()
                self.source = "fallback-sample"

        parsed_list = [parse_meteora_pool(r) for r in raw_pools if r.get("address")]
        by_mint: dict[str, list[dict[str, Any]]] = {}
        for p in parsed_list:
            by_mint.setdefault(p["token_mint"], []).append(p)
        if self.source == "live-meteora":
            dex_map = api.dexscreener_tokens([p["token_mint"] for p in parsed_list])

        # First-pass evaluation to rank candidates before optional on-chain active-bin & rugcheck inspection
        prelim: list[dict[str, Any]] = []
        for p in parsed_list:
            row = evaluate_pool(
                p,
                cfg,
                dex=dex_map.get(p["token_mint"]),
                sample=offline,
                rug={"tax_pct": 0.0, "is_token_2022": False, "verified": True} if offline else None,
                siblings=by_mint.get(p["token_mint"]),
                start_sol=start_sol,
            )
            prelim.append(row)

        prelim.sort(
            key=lambda r: (
                r["asym_pass"],
                r["passes_gates"],
                r["entry_trigger"] != "NONE",
                r["score"],
                r["est_yield_1h_pct"],
                r["vol_1h_usd"],
            ),
            reverse=True,
        )

        # Enrich top N candidates with RugCheck (Token-2022 tax), TA (5m OHLCV), and ±5 bin on-chain depth
        if self.source == "live-meteora":
            top_n = int(scfg.get("inspect_top_n") or 6)
            inspect_onchain = (inspect_onchain or cfg.get("recorder", {}).get("enabled") is True
                               or os.getenv("FARMER_LIVE") == "1"
                               or cfg.get("microstructure", {}).get("crowding_exit_enabled") is True)
            exec_ok, _ = node_bridge.executor_ready()
            for idx, row in enumerate(prelim[:top_n]):
                rug = api.rugcheck_summary(row["token_mint"])
                ta_info = ta.analyze_pool(row["pool"], timeframe="5m")
                onchain = node_bridge.inspect_active_bin(row["pool"], radius=5) if (inspect_onchain and exec_ok) else {}
                parsed = next(p for p in parsed_list if p["pool"] == row["pool"])
                observations[row["pool"]] = dict(parsed=parsed, dex=dex_map.get(row["token_mint"]),
                                                  rug=rug, onchain=onchain, ta_info=ta_info,
                                                  siblings=by_mint.get(row["token_mint"]))
                prelim[idx] = evaluate_pool(cfg=cfg, start_sol=start_sol, **observations[row["pool"]])
            prelim.sort(
                key=lambda r: (
                    r["asym_pass"],
                    r["passes_gates"],
                    r["entry_trigger"] != "NONE",
                    r["score"],
                    r["est_yield_1h_pct"],
                ),
                reverse=True,
            )

        if self.source == "live-meteora":
            now = time.time()
            for row in prelim:
                if row["oldest_observation"]:
                    row["data_age_sec"] = now - row["oldest_observation"]
                    if row["data_age_sec"] > cfg.get("microstructure", {}).get("max_age_sec", 120):
                        row["passes_gates"] = False
                        row["confidence"] = "stale"
                        if "Stale or missing timestamps" not in row["gate_notes"]:
                            row["gate_notes"].append("Stale or missing timestamps")
            try:
                self.recorder.record(prelim, cfg, now)
            except (OSError, ValueError, TypeError):
                self.last_error = "Tape recorder could not save scan"
        self._observations = observations
        self.last_rows = prelim
        self.last_regime = classify_regime(prelim)
        self.last_scan_at = int(time.time())
        return {
            "scanned_at": self.last_scan_at,
            "source": self.source,
            "error": self.last_error,
            "regime": self.last_regime,
            "pools": self.last_rows,
        }

    def due_alerts(self, cfg: dict[str, Any]) -> list[dict[str, Any]]:
        acfg = cfg.get("alerts") or {}
        if not acfg.get("telegram_enabled", True):
            return []
        min_score = float(acfg.get("min_alert_score") or 72)
        max_il_min = float(acfg.get("max_il_breakeven_min") or 15.0)
        require_ta = bool(acfg.get("require_ta_pass", True))
        cooldown_sec = float(acfg.get("cooldown_minutes") or 30) * 60.0
        now = time.time()
        due: list[dict[str, Any]] = []
        for row in self.last_rows:
            if row.get("hard_bans") or row.get("entry_trigger") not in ("TRIGGER_A", "TRIGGER_B", "TRIGGER_C"):
                continue
            if not row.get("passes_gates") or float(row.get("score") or 0) < min_score:
                continue
            if float(row.get("il_breakeven_min") or 999.0) > max_il_min:
                continue
            if require_ta and not row.get("ta_pass", False):
                continue
            pool = row["pool"]
            if now - self._alert_sent_at.get(pool, 0.0) >= cooldown_sec:
                self._alert_sent_at[pool] = now
                due.append(row)
        return due

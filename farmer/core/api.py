"""Stdlib-only API clients for Meteora DLMM, DexScreener, and RugCheck (fail-open)."""
from __future__ import annotations

import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

METEORA_BASE = "https://dlmm.datapi.meteora.ag"
DEXSCREENER_BASE = "https://api.dexscreener.com"
RUGCHECK_BASE = "https://api.rugcheck.xyz/v1"
SOL_MINT = "So11111111111111111111111111111111111111112"


def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


SSL_CONTEXT = _ssl_context()


def http_json(url: str, timeout: float = 12.0, retries: int = 2) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "solana-1bin-farmer/1.0",
            "Accept": "application/json",
        },
    )
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CONTEXT) as resp:
                return json.load(resp)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"GET {url} failed: {last_err}") from last_err


def list_sol_pools(page_size: int = 80, sort_by: str = "fee_tvl_ratio_24h:desc") -> list[dict]:
    """Fetch top SOL-quoted Meteora DLMM pools (both token_y=SOL and token_x=SOL)."""
    seen: dict[str, dict] = {}
    for side, size in (("token_y", page_size), ("token_x", max(10, page_size // 4))):
        params = urllib.parse.urlencode(
            {
                "filter_by": f"is_blacklisted=false && tvl>=5000 && {side}={SOL_MINT}",
                "sort_by": sort_by,
                "page": 1,
                "page_size": size,
            }
        )
        data = http_json(f"{METEORA_BASE}/pools?{params}", timeout=15.0)
        rows = list(data.get("data", []) if isinstance(data, dict) else [])
        for row in rows:
            addr = str(row.get("address") or "")
            if addr and addr not in seen:
                seen[addr] = row
    return list(seen.values())


def get_pool(address: str) -> dict:
    data = http_json(f"{METEORA_BASE}/pools/{address}", timeout=12.0)
    return data if isinstance(data, dict) else {}


def get_ohlcv(address: str, timeframe: str = "5m", hours: int = 4) -> list[dict]:
    """Fetch recent OHLCV candles for a Meteora DLMM pool (stdlib-only, fail-open)."""
    end_ts = int(time.time())
    start_ts = end_ts - max(1, int(hours)) * 3600
    params = urllib.parse.urlencode(
        {"timeframe": timeframe, "start_time": start_ts, "end_time": end_ts}
    )
    try:
        data = http_json(f"{METEORA_BASE}/pools/{address}/ohlcv?{params}", timeout=10.0, retries=1)
        rows = data.get("data", []) if isinstance(data, dict) else []
        return sorted(rows, key=lambda r: int(r.get("timestamp") or 0))
    except Exception:
        return []


def dexscreener_tokens(mints: list[str]) -> dict[str, dict]:
    """Batch-fetch token market cap, age, and aggregated DEX volume from DexScreener (up to 30 per call)."""
    out: dict[str, dict] = {}
    unique = [m for m in dict.fromkeys(mints) if m and m != SOL_MINT]
    for i in range(0, len(unique), 28):
        batch = unique[i : i + 28]
        try:
            rows = http_json(f"{DEXSCREENER_BASE}/tokens/v1/solana/{','.join(batch)}", timeout=10.0, retries=1)
        except Exception:
            continue
        if not isinstance(rows, list):
            continue
        by_mint: dict[str, list[dict]] = {}
        for pair in rows:
            base = (pair.get("baseToken") or {}).get("address")
            if base:
                by_mint.setdefault(base, []).append(pair)
        for mint, pairs in by_mint.items():
            best = max(pairs, key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0))
            agg_5m = sum(float((p.get("volume") or {}).get("m5") or 0) for p in pairs)
            agg_1h = sum(float((p.get("volume") or {}).get("h1") or 0) for p in pairs)
            agg_6h = sum(float((p.get("volume") or {}).get("h6") or 0) for p in pairs)
            agg_24h = sum(float((p.get("volume") or {}).get("h24") or 0) for p in pairs)
            created_ms = min((int(p.get("pairCreatedAt") or 0) for p in pairs if p.get("pairCreatedAt")), default=0)
            flow = {}
            for pair in pairs:
                counts = (pair.get("txns") or {}).get("m5") or {}
                if pair.get("pairAddress"):
                    flow[pair["pairAddress"]] = {
                        "buys": counts.get("buys"), "sells": counts.get("sells"),
                        "volume": (pair.get("volume") or {}).get("m5"),
                    }
            out[mint] = {
                "observed_at": time.time(),
                "pool_flow": flow,
                "mcap_usd": float(best.get("marketCap") or best.get("fdv") or 0),
                "price_usd": float(best.get("priceUsd") or 0),
                "price_change_5m": float((best.get("priceChange") or {}).get("m5") or 0),
                "price_change_1h": float((best.get("priceChange") or {}).get("h1") or 0),
                "agg_vol_5m": agg_5m,
                "agg_vol_1h": agg_1h,
                "agg_vol_6h": agg_6h,
                "agg_vol_24h": agg_24h,
                "created_ms": created_ms,
                "image_url": (best.get("info") or {}).get("imageUrl") or "",
            }
    return out


def rugcheck_summary(mint: str) -> dict:
    """Only a verified legacy SPL mint can be classified as tax free.

    A risk summary alone cannot establish the token program or epoch fees.
    """
    unknown = {"tax_pct": None, "is_token_2022": None, "score": None,
               "risks": [], "verified": False}
    try:
        data = http_json(f"{RUGCHECK_BASE}/tokens/{urllib.parse.quote(mint, safe='')}/report",
                         timeout=8.0, retries=2)
        if not isinstance(data, dict) or not mint or data.get("mint") != mint:
            return unknown
        raw_risks = data.get("risks")
        # RugCheck returns `risks: null` on clean tokens with zero warnings.
        if raw_risks is None:
            risks = []
        elif isinstance(raw_risks, list):
            risks = raw_risks
        else:
            return unknown
        program = data.get("tokenProgram")
        if not program:
            return unknown
        names = [str(r["name"]) for r in risks if isinstance(r, dict) and "name" in r]
        legacy = program == "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
        if not legacy or any("transfer fee" in n.lower() or "tax" in n.lower() for n in names):
            return {**unknown, "risks": names[:4],
                    "is_token_2022": True if program == "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb" else None}
        return {"tax_pct": 0.0, "is_token_2022": False, "verified": True,
                "score": data.get("score"), "risks": names[:4]}
    except (RuntimeError, ValueError, KeyError, TypeError, AttributeError, OSError):
        return unknown

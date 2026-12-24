"""Model Study: run one fixed strategy on many coins, around the clock, and learn which coins suit it (paper only).

The model is the median behaviour of two public 1-bin wallets, read from the chain on 2026-12-24: 1.5 SOL, one
bin under the price, follow the price with zero swaps, no time limit. It never changes while the study runs, so
results differ by coin and not by settings.

Coins are not picked by score. Every other trial looks for a calm coin and the rest for any other coin, at
random, because a pattern only shows when both kinds are tested. Every coin is compared at the same 4-hour mark.
A coin that is ahead then keeps running for up to 24 hours, which is reported apart.
"""
from __future__ import annotations

import math
import os
import random
import time
from statistics import mean, median
from typing import Any, Callable

from . import api
from .coin_lab import CoinLab, new_lane
from .paper_sim import finite

MODEL: dict[str, Any] = {
    "oor_mode": "flip", "offset": 1, "bins": 1, "rebalance_delay_sec": 6, "min_oos_bins": 2,
    "max_consecutive_down_flips": 5, "stop_loss_pct": -10.0, "max_hold_hours": None, "take_profit_pct": None,
    "trailing_stop_trigger_pct": None, "trailing_stop_drop_pct": None,
}
SIZE_SOL = 1.5
CHECK_SEC = 4 * 3600
MAX_SEC = 24 * 3600
NO_ENTRY_SEC = 15 * 60
BROKEN_GAP_SEC = 15 * 60      # The server was off. Such a trial is thrown away.
RETEST_SEC = 24 * 3600
PICK_EVERY_SEC = 60
TARGET_COINS = 40
MAX_RESULTS = 2000
SUITS_PCT = 1.0

# Thresholds were fixed before the first trial. Moving them after seeing results would invent a pattern.
CALM_SWING_PCT, CALM_MOVE_PCT = 7.0, 5.0
FEATURES = (
    ("swing_5m_pct", "Average 5-minute swing", CALM_SWING_PCT, "%"),
    ("move_1h_pct", "Price move over 1h, up or down", CALM_MOVE_PCT, "%"),
    ("age_h", "Pool age", 24.0, "h"),
    ("mcap_usd", "Market cap", 600_000.0, "$"),
    ("tvl_usd", "Pool TVL", 20_000.0, "$"),
    ("vol_tvl_1h_pct", "1h volume / TVL", 20.0, "%"),
    ("fee_ratio", "Fee / bin step", 2.0, "x"),
)


def eligible(row: dict[str, Any]) -> bool:
    """Pools of the kind the wallets used. Safety scores are not applied, because this never trades."""
    return (not row.get("sample") and 80 <= (row.get("bin_step_bps") or 0) <= 200
            and (row.get("base_fee_pct") or 0) >= 0.8 and (row.get("vol_1h_usd") or 0) >= 500
            and 50_000 <= (row.get("mcap_usd") or 0) <= 50_000_000)


def features(row: dict[str, Any], candles: list[dict[str, Any]], created_at: float | None, now: float) -> dict[str, Any] | None:
    """What was known at entry. None when the last hour has too little price history to judge."""
    bars = [[finite(c.get(k)) for k in ("open", "high", "low", "close")] for c in candles
            if now - 3900 <= (finite(c.get("timestamp")) or 0) <= now]
    bars = [b for b in bars if all(v and v > 0 for v in b)]
    if len(bars) < 6:
        return None
    # The gap between bars counts too: a pool can jump without a trade inside the bar.
    path = [bars[0][0], *(b[3] for b in bars)]
    step = float(row["bin_step_bps"]) / 100
    return {
        "swing_5m_pct": round(100 * mean(max(b[1], prev) / min(b[2], prev) - 1 for prev, b in zip(path, bars)), 3),
        "move_1h_pct": round(100 * abs(path[-1] / path[0] - 1), 3),
        "age_h": round((now - created_at) / 3600, 2) if created_at else None,
        "mcap_usd": row.get("mcap_usd"), "tvl_usd": row.get("tvl_usd"),
        "vol_tvl_1h_pct": row.get("vol_tvl_1h_pct"), "fee_ratio": round(float(row["base_fee_pct"]) / step, 3),
    }


def is_calm(f: dict[str, Any]) -> bool:
    return f["swing_5m_pct"] < CALM_SWING_PCT and f["move_1h_pct"] < CALM_MOVE_PCT


def rank_p(a: list[float], b: list[float]) -> float:
    """Two-sided rank-sum p-value (normal approximation, tie corrected). Ranks, so one lucky coin cannot decide it."""
    pool = sorted([(v, 0) for v in a] + [(v, 1) for v in b])
    n, rank_sum, ties, i = len(pool), 0.0, 0.0, 0
    while i < n:
        j = i
        while j < n and pool[j][0] == pool[i][0]:
            j += 1
        rank_sum += (i + j + 1) / 2 * sum(1 for _, side in pool[i:j] if side == 0)
        ties += (j - i) ** 3 - (j - i)
        i = j
    var = len(a) * len(b) / 12 * (n + 1 - ties / (n * (n - 1)))
    if var <= 0:
        return 1.0
    z = max(0.0, abs(rank_sum - len(a) * (n + 1) / 2) - 0.5) / math.sqrt(var)
    return math.erfc(z / math.sqrt(2))


def _side(rows: list[dict[str, Any]]) -> dict[str, Any]:
    nets = [r["net_4h_pct"] for r in rows]
    return {"n": len(nets), "win_pct": round(100 * sum(v > 0 for v in nets) / len(nets)) if nets else None,
            "median_pct": round(median(nets), 3) if nets else None, "mean_pct": round(mean(nets), 3) if nets else None}


def evaluate(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare coins by what was known at entry. A coin tested twice counts once, with its latest result."""
    rows = list({r["token_mint"]: r for r in results}.values())

    def compare(name: str, low: list, high: list, low_label: str, high_label: str) -> dict[str, Any]:
        enough = min(len(low), len(high)) >= 10
        p = rank_p([r["net_4h_pct"] for r in low], [r["net_4h_pct"] for r in high]) if enough else None
        # Eight comparisons run at once, so one in twenty is not surprising. Demand far more before calling it clear.
        verdict = "too few coins" if p is None else "clear" if p < 0.005 else "leaning" if p < 0.05 else "no difference"
        return {"name": name, "low": {"label": low_label, **_side(low)}, "high": {"label": high_label, **_side(high)},
                "p": None if p is None else round(p, 4), "verdict": verdict}

    def show(value: float, unit: str) -> str:
        return f"${value:,.0f}" if unit == "$" else f"{value:g}{unit}"

    patterns = [compare("Calm coin (small swings, flat last hour)", [r for r in rows if not is_calm(r["features"])],
                        [r for r in rows if is_calm(r["features"])], "other", "calm")]
    for key, name, limit, unit in FEATURES:
        known = [r for r in rows if r["features"].get(key) is not None]
        patterns.append(compare(name, [r for r in known if r["features"][key] < limit],
                                [r for r in known if r["features"][key] >= limit],
                                f"under {show(limit, unit)}", f"{show(limit, unit)} or more"))
    ranked = sorted(rows, key=lambda r: r["net_4h_pct"], reverse=True)
    nets = sorted((r["net_4h_pct"] for r in rows), reverse=True)
    return {"coins": len(rows), "target": TARGET_COINS, "overall": _side(rows),
            # The wallets earned everything from a few coins. This shows whether the paper result does too.
            "mean_without_best3_pct": round(mean(nets[3:]), 3) if len(nets) > 5 else None,
            "patterns": patterns,
            "suits": [r for r in ranked if r["net_4h_pct"] >= SUITS_PCT][:15],
            "avoid": [r for r in reversed(ranked) if r["net_4h_pct"] <= -SUITS_PCT][:15]}


class ModelStudy(CoinLab):
    FILE = "model_study.json"
    MAX_COINS = 3              # One on-chain read costs 7 RPC calls, so more coins would mean staler data for all.

    def __init__(self, *args: Any, candles: Callable[..., list] | None = None,
                 rugcheck: Callable[[str], dict] | None = None, rng: random.Random | None = None, **kwargs: Any):
        self.enabled = False
        self.results: list[dict[str, Any]] = []
        self.tested: dict[str, float] = {}
        self.discarded = self.picks = 0
        self.note = ""
        self._picked_at = 0.0
        self._candles = candles or (lambda pool: api.get_ohlcv(pool, "5m", 2))
        self._rugcheck = rugcheck or api.rugcheck_summary
        self._rng = rng or random.Random()
        super().__init__(*args, **kwargs)

    def _restore(self, data: dict[str, Any]) -> None:
        self.enabled, self.results, self.tested = data["enabled"], data["results"], data["tested"]
        self.discarded, self.picks = data["discarded"], data["picks"]

    def _extra(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "results": self.results, "tested": self.tested,
                "discarded": self.discarded, "picks": self.picks}

    def _new_lanes(self) -> dict[str, dict[str, Any]]:
        return {"lanes": {"model": new_lane()}, "holds": {}}

    def _params(self, key: str, leader: str | None) -> dict[str, Any]:
        return MODEL

    def _pick_leader(self, coin: dict[str, Any], obs: Any) -> None:
        """One lane, nothing to choose."""

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            if enabled and self.error:
                raise ValueError(self.error)
            self.enabled = bool(enabled)
            if not enabled:
                for coin in self.coins:
                    if coin["running"]:
                        coin["broken"] = True  # Cut short by the operator, so not a fair result.
                        self.stop(coin["id"])
            self._save()

    # ---- loop ----------------------------------------------------------
    def tick(self, cfg: dict[str, Any], now: float | None = None, rows: list[dict[str, Any]] | None = None) -> None:
        if self.error or os.environ.get("FARMER_OFFLINE") == "1" or not (self.enabled or self.coins):
            return
        at = time.time() if now is None else now
        with self._lock:
            for coin in self.coins:
                if coin["running"] and at - coin.get("seen_at", at) > BROKEN_GAP_SEC:
                    coin["broken"] = True
                    self.stop(coin["id"])
                coin["seen_at"] = at
        super().tick(cfg, now)
        with self._lock:
            for coin in list(self.coins):
                self._advance(coin, at)
        if self.enabled and len(self.coins) < self.MAX_COINS and at - self._picked_at >= PICK_EVERY_SEC:
            self._picked_at = at
            self._pick(rows or [], cfg, at)

    def _advance(self, coin: dict[str, Any], now: float) -> None:
        lane, age = coin["lanes"]["model"], now - coin["started_at"]
        net = 100 * self._equity(coin, lane) / coin["size_sol"]
        if coin["running"]:
            if age >= NO_ENTRY_SEC and not lane["cycle"] and not lane["cycles"]:
                coin["broken"] = True
                self.stop(coin["id"])
            elif age >= CHECK_SEC:
                if coin.get("net_4h_pct") is None:
                    coin["net_4h_pct"] = round(net, 4)
                if coin["net_4h_pct"] <= 0 or age >= MAX_SEC:
                    self.stop(coin["id"])
        if coin["running"] or lane["cycle"]:
            return
        self.coins.remove(coin)
        if coin.get("broken") and coin.get("net_4h_pct") is None:
            self.discarded += 1
        else:
            self.results = [*self.results, {
                "symbol": coin["info"]["symbol"], "pool": coin["info"]["pool"], "token_mint": coin["info"]["token_mint"],
                "started_at": coin["started_at"], "hours": round(age / 3600, 2), "net_4h_pct": coin["net_4h_pct"],
                "net_pct": round(100 * lane["closed_net"] / coin["size_sol"], 4),
                "fees_pct": round(100 * lane["fees"] / coin["size_sol"], 4),
                "costs_pct": round(100 * lane["costs"] / coin["size_sol"], 4), "cycles": lane["cycles"],
                "rebalances": lane["rebalances"], "gaps": lane["excluded"], "last_exit": lane["last_exit"],
                "tax_verified": coin["info"]["tax_pct"] is not None, "features": coin["features"]}][-MAX_RESULTS:]
        self._save()

    def _pick(self, rows: list[dict[str, Any]], cfg: dict[str, Any], now: float) -> None:
        """Start one trial. Alternates between a calm coin and any other, at random within each kind."""
        self.tested = {k: v for k, v in self.tested.items() if now - v < RETEST_SEC}
        running = {c["info"]["token_mint"] for c in self.coins}
        pools = [r for r in rows if eligible(r) and r["token_mint"] not in running and r["token_mint"] not in self.tested]
        self._rng.shuffle(pools)
        want_calm, spare = self.picks % 2 == 0, None
        for row in pools[:8]:
            try:
                created = finite(self.feed._pool_meta(row["pool"], now).get("created_at"))
            except RuntimeError:
                continue
            f = features(row, self._candles(row["pool"]), created / 1000 if created else None, now)
            if f and is_calm(f) == want_calm:
                break
            spare = spare or (f and (row, f))
        else:
            if not spare:
                self.note = "Belum ada koin baru yang pas. Dicari lagi tiap menit."
                return
            row, f = spare
        self.tested[row["token_mint"]] = now
        rug = self._rugcheck(row["token_mint"])
        if (rug.get("tax_pct") or 0) > 0 or any("transfer fee" in str(r).lower() for r in rug.get("risks") or []):
            self.note = f"{row['symbol']} dilewati karena ada pajak transfer."
            return
        coin = self.start(row, SIZE_SOL, cfg, rug)
        with self._lock:
            coin.update(features=f, started_at=now, seen_at=now)
            self.picks += 1
            self.note = ""
            self._save()

    # ---- view ----------------------------------------------------------
    def view(self, now: float | None = None) -> dict[str, Any]:
        with self._lock:
            base = super().view(now)
            extra = {c["id"]: {"features": c.get("features"), "net_4h_pct": c.get("net_4h_pct"),
                               "calm": is_calm(c["features"]) if c.get("features") else None} for c in self.coins}
            return {"enabled": self.enabled, "running": [{**c, **extra[c["id"]]} for c in base["coins"]],
                    "error": self.error, "feed_error": self.feed.error, "note": self.note, "discarded": self.discarded,
                    "trials": len(self.results), "size_sol": SIZE_SOL, "evaluation": evaluate(self.results),
                    "tape": [{"symbol": r["symbol"], "net_4h_pct": r["net_4h_pct"]}
                             for r in list({r["token_mint"]: r for r in self.results}.values())[-120:]]}

    def report(self) -> str:
        view = self.view()
        ev = view["evaluation"]

        def coin(r: dict[str, Any]) -> str:
            shown = ", ".join(f"{k} {v:g}" for k, v in r["features"].items() if v is not None)
            return (f"- {r['symbol']} 4h {r['net_4h_pct']:+.2f}%, final {r['net_pct']:+.2f}% after {r['hours']:.1f}h, fees "
                    f"{r['fees_pct']:.2f}%, costs {r['costs_pct']:.2f}%, {r['rebalances']} moves, {r['cycles']} cycles, "
                    f"{r['gaps']} with data gaps, last exit: {r['last_exit']}, tax {'verified' if r['tax_verified'] else 'unverified'} | {shown}")

        def side(s: dict[str, Any]) -> str:
            return f"{s['label']}: n={s['n']}" + (f", win {s['win_pct']}%, median {s['median_pct']:+.2f}%, mean {s['mean_pct']:+.2f}%" if s["n"] else "")

        latest = sorted(self.results, key=lambda r: r["started_at"], reverse=True)[:80]
        return "\n".join([
            "# Model Study report (paper only)",
            f"Model: {SIZE_SOL} SOL, {', '.join(f'{k}={v}' for k, v in MODEL.items())}",
            f"Coins finished: {ev['coins']} of {TARGET_COINS}. Trials {view['trials']}, discarded {view['discarded']}. "
            f"Study {'on' if self.enabled else 'off'}. Feed: {self.feed.error or 'ok'}. {view['note']}",
            f"All coins at 4h: {side({'label': 'all', **ev['overall']})}. Mean without the best 3: {ev['mean_without_best3_pct']}",
            "", "## Patterns",
            *(f"- {p['name']}: {p['verdict']} (p={p['p']}) | {side(p['low'])} | {side(p['high'])}" for p in ev["patterns"]),
            "", "## Running", *([f"- {c['symbol']} {c['lanes'][0]['net_sol']:+.4f} SOL" for c in view["running"]] or ["- none"]),
            "", "## Coins, newest first", *(map(coin, latest) if latest else ["- none yet"]), ""])

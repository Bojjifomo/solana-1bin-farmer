"""Model Study: run several methods side by side on many coins and look for what the good ones share (paper only).

The base method is the median behaviour of two public 1-bin wallets, read from the chain on 2026-12-24: 1.5 SOL,
one bin under the price, follow the price with zero swaps. Every other method changes exactly one thing. All of
them trade the same coin on the same observations, so a difference between two methods is not the coin's doing.

Coins are not picked by score. Every other trial looks for a calm coin and the rest for any other coin, at
random, because a pattern only shows when both kinds are tested. Every coin runs for 8 hours whatever happens,
is marked at 1, 2, 4 and 8 hours, and is compared at 4. Dropping losers early would flatter the later marks.

Searching many methods and traits always finds something that looks good by luck. So the first 40 coins only
suggest a rule. The rule is then fixed, and only coins tested after that can confirm it.
"""
from __future__ import annotations

import math
import os
import random
import time
from dataclasses import replace
from statistics import NormalDist, mean, median, stdev
from typing import Any, Callable

from . import api
from .coin_lab import CoinLab, new_lane
from .paper_sim import finite, wall_metrics

MODEL: dict[str, Any] = {
    "oor_mode": "flip", "offset": 1, "bins": 1, "rebalance_delay_sec": 6, "min_oos_bins": 2,
    "max_consecutive_down_flips": 5, "stop_loss_pct": -10.0, "max_hold_hours": None, "take_profit_pct": None,
    "trailing_stop_trigger_pct": None, "trailing_stop_drop_pct": None,
}
# `once` means the first exit is final. Without it a lane re-enters after a ten minute pause.
METHODS: dict[str, dict[str, Any]] = {
    "base": MODEL,
    "once": {**MODEL, "once": True},
    "tight": {**MODEL, "once": True, "stop_loss_pct": -5.0},
    "take": {**MODEL, "once": True, "take_profit_pct": 3.0},
    "swap": {**MODEL, "oor_mode": "swap"},
    "far": {**MODEL, "offset": 2},
    "wide": {**MODEL, "bins": 3},
}
METHOD_NAMES = {
    "base": "Wallet model", "once": "Stop after the first exit", "tight": "Stop loss 5%, then stop",
    "take": "Take profit 3%, then stop", "swap": "Swap to SOL out of range", "far": "Two bins under the price",
    "wide": "Three bins wide",
}
SERIES = 2                    # Series 1 could not see fees earned between two reads, so it is kept apart.
SIZE_SOL = 1.5
MARKS_H = (1, 2, 4, 8)
JUDGE_H = 4
MAX_SEC = 8 * 3600
NO_ENTRY_SEC = 15 * 60
BROKEN_GAP_SEC = 15 * 60      # The server was off. Such a trial is thrown away.
RETEST_SEC = 72 * 3600
PICK_EVERY_SEC = 60
SAVE_SEC = 60
COMPACT_AT = 25
TARGET_COINS = 40
CONFIRM_MIN, CONFIRM_MAX = 15, 40
MAX_RESULTS = 2000
SUITS_PCT = 1.0

# Thresholds for the balanced pick were fixed before the first trial.
CALM_SWING_PCT, CALM_MOVE_PCT = 7.0, 5.0
FEATURES = (
    ("swing_5m_pct", "Average 5-minute swing", "%"),
    ("move_1h_pct", "Price move over 1h, up or down", "%"),
    ("trend_1h_pct", "Price direction over 1h", "%"),
    ("trend_15m_pct", "Price direction over 15m", "%"),
    ("off_high_pct", "Distance under the 1h high", "%"),
    ("age_h", "Pool age", "h"),
    ("mcap_usd", "Market cap", "$"),
    ("tvl_usd", "Pool TVL", "$"),
    ("vol_tvl_1h_pct", "1h volume / TVL", "%"),
    ("fee_ratio", "Fee / bin step", "x"),
    ("share_pct", "Our share of the entry bin", "%"),
    ("wall_ratio", "Buy wall under the entry bin", "x"),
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
    if row.get("sol_is_x"):  # The pool quotes SOL in tokens. Flip it, or a pump would read as a dump.
        bars = [[1 / o, 1 / low, 1 / h, 1 / c] for o, h, low, c in bars]
    # The gap between bars counts too: a pool can jump without a trade inside the bar.
    path = [bars[0][0], *(b[3] for b in bars)]
    step = float(row["bin_step_bps"]) / 100
    return {
        "swing_5m_pct": round(100 * mean(max(b[1], prev) / min(b[2], prev) - 1 for prev, b in zip(path, bars)), 3),
        "move_1h_pct": round(100 * abs(path[-1] / path[0] - 1), 3),
        "trend_1h_pct": round(100 * (path[-1] / path[0] - 1), 3),
        "trend_15m_pct": round(100 * (path[-1] / path[-4] - 1), 3),
        "off_high_pct": round(100 * (1 - path[-1] / max(path[-1], *(b[1] for b in bars))), 3),
        "age_h": round((now - created_at) / 3600, 2) if created_at else None,
        "mcap_usd": row.get("mcap_usd"), "tvl_usd": row.get("tvl_usd"),
        "vol_tvl_1h_pct": row.get("vol_tvl_1h_pct"), "fee_ratio": round(float(row["base_fee_pct"]) / step, 3),
    }


def is_calm(f: dict[str, Any]) -> bool:
    return f["swing_5m_pct"] < CALM_SWING_PCT and f["move_1h_pct"] < CALM_MOVE_PCT


def _ranks(values: list[float]) -> list[float]:
    order, out, i = sorted(range(len(values)), key=values.__getitem__), [0.0] * len(values), 0
    while i < len(order):
        j = i
        while j < len(order) and values[order[j]] == values[order[i]]:
            j += 1
        for k in order[i:j]:
            out[k] = (i + j + 1) / 2
        i = j
    return out


def trend(xs: list[float], ys: list[float]) -> tuple[float, float]:
    """Spearman rank correlation and its two-sided p-value. Ranks, so one lucky coin cannot decide it."""
    a, b = _ranks(xs), _ranks(ys)
    ma, mb = mean(a), mean(b)
    va, vb = sum((v - ma) ** 2 for v in a), sum((v - mb) ** 2 for v in b)
    if va <= 0 or vb <= 0:
        return 0.0, 1.0
    rho = sum((x - ma) * (y - mb) for x, y in zip(a, b)) / math.sqrt(va * vb)
    return rho, math.erfc(abs(rho) * math.sqrt(len(xs) - 1) / math.sqrt(2))


def paired_p(diffs: list[float]) -> float:
    """Two-sided signed-rank p-value (normal approximation) for one method against another on the same coins."""
    diffs = [d for d in diffs if abs(d) > 1e-9]
    n = len(diffs)
    if n < 10:
        return 1.0
    plus = sum(r for r, d in zip(_ranks([abs(d) for d in diffs]), diffs) if d > 0)
    z = max(0.0, abs(plus - n * (n + 1) / 4) - 0.5) / math.sqrt(n * (n + 1) * (2 * n + 1) / 24)
    return math.erfc(z / math.sqrt(2))


def verdict(p: float | None) -> str:
    # About twenty comparisons run at once, so one in twenty is not surprising. Demand far more before calling it clear.
    return "too few coins" if p is None else "clear" if p < 0.0025 else "leaning" if p < 0.05 else "no difference"


def _stats(nets: list[float]) -> dict[str, Any]:
    if not nets:
        return {"n": 0, "win_pct": None, "median_pct": None, "mean_pct": None}
    return {"n": len(nets), "win_pct": round(100 * sum(v > 0 for v in nets) / len(nets)),
            "median_pct": round(median(nets), 3), "mean_pct": round(mean(nets), 3)}


def _net(row: dict[str, Any], method: str, hour: int = JUDGE_H) -> float | None:
    return row["methods"][method]["marks"].get(str(hour))


def _edge(nets: list[float]) -> float:
    """Mean gain against its own noise, with the best and worst coin pulled in to the next one."""
    v = sorted(nets)
    v[0], v[-1] = v[1], v[-2]
    spread = stdev(v)
    return mean(v) / (spread / math.sqrt(len(v))) if spread > 0 else 0.0


def _fits(row: dict[str, Any], rule: dict[str, Any]) -> bool:
    if not rule["feature"]:
        return True
    value = row["features"].get(rule["feature"])
    return value is not None and (value < rule["limit"] if rule["side"] == "low" else value >= rule["limit"])


def find_rule(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The best method, alone or on half of the coins by one trait, among the first TARGET_COINS coins.

    Those coins only suggest the rule, and they suggest too much: the best of about 170 tries looks good by luck.
    The verdict comes from the coins after them, which had no say in choosing it.
    """
    if len(rows) < TARGET_COINS:
        return None
    first, later = rows[:TARGET_COINS], rows[TARGET_COINS:]
    options = [{"feature": None, "side": None, "limit": None}]
    for key, _, _ in FEATURES:
        known = [r["features"][key] for r in first if r["features"].get(key) is not None]
        if len(known) >= 20:
            options += [{"feature": key, "side": side, "limit": median(known)} for side in ("low", "high")]
    best, score = None, 0.0
    for option in options:
        group = [r for r in first if _fits(r, option)]
        if len(group) < 10:
            continue
        for method in METHODS:
            edge = _edge([_net(r, method) for r in group])
            if edge > score:
                best, score = {**option, "method": method}, edge
    if not best:
        return {"status": "none", "tried": len(options) * len(METHODS)}
    found = [_net(r, best["method"]) for r in first if _fits(r, best)]
    # Judged once, on the first CONFIRM_MAX matching coins, and early only when the result is already strong.
    fresh = [_net(r, best["method"]) for r in later if _fits(r, best)][:CONFIRM_MAX]
    p = 1 - NormalDist().cdf(_edge(fresh)) if len(fresh) >= CONFIRM_MIN else None
    status = ("testing" if p is None else "confirmed" if p < (0.05 if len(fresh) == CONFIRM_MAX else 0.005)
              else "failed" if len(fresh) == CONFIRM_MAX else "testing")
    return {**best, "status": status, "tried": len(options) * len(METHODS), "found": _stats(found),
            "fresh": _stats(fresh), "p": None if p is None else round(p, 4), "need": CONFIRM_MAX}


def evaluate(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Everything the study knows. A coin tested twice counts once, with its first result."""
    by_mint: dict[str, dict[str, Any]] = {}
    for r in sorted(results, key=lambda r: r["started_at"]):
        by_mint.setdefault(r["token_mint"], r)
    rows = list(by_mint.values())
    base = [_net(r, "base") for r in rows]
    enough = len(rows) >= 20

    methods = []
    for key in METHODS:
        nets = [_net(r, key) for r in rows]
        p = paired_p([n - b for n, b in zip(nets, base)]) if enough and key != "base" else None
        methods.append({
            "key": key, "name": METHOD_NAMES[key], **_stats(nets),
            "fees_pct": round(median(r["methods"][key]["fees_pct"] for r in rows), 3) if rows else None,
            "vs_base_pct": round(median(n - b for n, b in zip(nets, base)), 3) if rows else None,
            "p": None if p is None else round(p, 4), "verdict": "base" if key == "base" else verdict(p),
            "hours": [{"h": h, **_stats([v for r in rows if (v := _net(r, key, h)) is not None])} for h in MARKS_H]})

    patterns = []
    for key, name, unit in FEATURES:
        known = sorted((r for r in rows if r["features"].get(key) is not None), key=lambda r: r["features"][key])
        rho, p = trend([r["features"][key] for r in known], [_net(r, "base") for r in known]) if len(known) >= 20 else (None, None)
        cut = len(known) // 3
        thirds = [known[:cut], known[cut:len(known) - cut], known[len(known) - cut:]] if cut >= 3 else []
        patterns.append({
            "key": key, "name": name, "unit": unit, "rho": None if rho is None else round(rho, 3),
            "p": None if p is None else round(p, 4), "verdict": verdict(p),
            "thirds": [{"from": g[0]["features"][key], "to": g[-1]["features"][key], **_stats([_net(r, "base") for r in g])}
                       for g in thirds]})
    patterns.sort(key=lambda x: (x["p"] is None, x["p"] or 0))

    lost = [r for r in rows if _net(r, "base") <= 0]
    why = {
        "fees_pct": round(median(r["methods"]["base"]["fees_pct"] for r in rows), 3),
        "price_pct": round(median(r["price_4h_pct"] for r in rows), 3),
        "price_loss_pct": round(median(_net(r, "base") - r["methods"]["base"]["fees_pct"] + r["methods"]["base"]["costs_pct"]
                                       for r in rows), 3),
        "costs_pct": round(median(r["methods"]["base"]["costs_pct"] for r in rows), 3),
        "lost": len(lost), "lost_price_down": sum(r["price_4h_pct"] < 0 for r in lost),
    } if rows else None
    ranked = sorted(rows, key=lambda r: _net(r, "base"), reverse=True)
    top = sorted(base, reverse=True)
    return {"coins": len(rows), "target": TARGET_COINS, "overall": _stats(base),
            # The wallets earned everything from a few coins. This shows whether the paper result does too.
            "mean_without_best3_pct": round(mean(top[3:]), 3) if len(top) > 5 else None,
            "why": why, "methods": methods, "patterns": patterns, "rule": find_rule(rows),
            "suits": [r for r in ranked if _net(r, "base") >= SUITS_PCT][:15],
            "avoid": [r for r in reversed(ranked) if _net(r, "base") <= -SUITS_PCT][:15],
            "tape": [{"symbol": r["symbol"], "net_4h_pct": _net(r, "base")} for r in rows[-120:]]}


class ModelStudy(CoinLab):
    FILE = "model_study.json"
    CHART = False              # Seven lanes on ten coins day and night would bloat the state file.
    MAX_COINS = 10             # One batched read covers them all, so more coins cost no extra calls.

    def __init__(self, *args: Any, candles: Callable[..., list] | None = None,
                 rugcheck: Callable[[str], dict] | None = None, rng: random.Random | None = None, **kwargs: Any):
        self.enabled = False
        self.results: list[dict[str, Any]] = []
        self.archive: list[dict[str, Any]] = []
        self.tested: dict[str, float] = {}
        self.discarded = self.picks = 0
        self.note = ""
        self._picked_at = self._saved_at = 0.0
        self._candles = candles or (lambda pool: api.get_ohlcv(pool, "5m", 2))
        self._rugcheck = rugcheck or api.rugcheck_summary
        self._rng = rng or random.Random()
        super().__init__(*args, **kwargs)

    def _restore(self, data: dict[str, Any]) -> None:
        self.enabled = data["enabled"]
        if data.get("series") != SERIES:
            # Results without measured fees would bias every comparison. They are kept, but start no new series.
            self.archive, self.coins = data["results"], []
            return
        self.results, self.tested, self.archive = data["results"], data["tested"], data["archive"]
        self.discarded, self.picks = data["discarded"], data["picks"]

    def _extra(self) -> dict[str, Any]:
        return {"series": SERIES, "enabled": self.enabled, "results": self.results, "archive": self.archive,
                "tested": self.tested, "discarded": self.discarded, "picks": self.picks}

    def _new_lanes(self) -> dict[str, dict[str, Any]]:
        return {"lanes": {k: new_lane() for k in METHODS}, "holds": {}}

    def _params(self, key: str, leader: str | None) -> dict[str, Any]:
        return METHODS[key]

    def _pick_leader(self, coin: dict[str, Any], obs: Any) -> None:
        """Every method is fixed. Nothing follows anything."""

    def _after_step(self, coin: dict[str, Any], key: str, lane: dict[str, Any]) -> None:
        cycle = lane["cycle"]
        if len(cycle.fills) > COMPACT_AT:
            cycle.compact_tape()
        super()._after_step(coin, key, lane)
        if cycle.status == "CLOSED" and METHODS[key].get("once"):
            lane["wait_until"] = coin["started_at"] + 10 * MAX_SEC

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
            coins = list(self.coins)
        if coins:
            self.feed.refresh([c["info"] for c in coins], now=at,
                              cap=int((cfg.get("arena") or {}).get("daily_rpc_call_cap", 50_000)))
        for coin in coins:
            obs = self.feed.observe(coin["info"], now=at, cap=0)
            if obs:
                obs = replace(obs, swap_cost_pct=self._quote(coin, obs, False))
            with self._lock:
                if coin not in self.coins:
                    continue
                if obs:
                    self._latest[coin["id"]] = obs
                    self._describe(coin, obs)
                    self._step(coin, obs)
                self._expire(coin, at)
                self._advance(coin, at)
        with self._lock:
            if coins and at - self._saved_at >= SAVE_SEC:  # Up to a minute of a paper trial can be lost in a crash.
                self._saved_at = at
                self._save()
        if self.enabled and len(self.coins) < self.MAX_COINS and at - self._picked_at >= PICK_EVERY_SEC:
            self._picked_at = at
            self._pick(rows or [], cfg, at)

    @staticmethod
    def _describe(coin: dict[str, Any], obs: Any) -> None:
        """Depth at entry comes from the first on-chain read, and the price path from every read."""
        if "price_start" not in coin:
            bid, wall = obs.depth(obs.active_bin - 1), wall_metrics(obs)["wall_ratio"]
            coin["price_start"] = coin["price_low"] = obs.price
            coin["features"].update(share_pct=None if bid is None else round(100 * SIZE_SOL / (bid + SIZE_SOL), 3),
                                    wall_ratio=None if wall is None else round(min(wall, 1000.0), 3))
        coin["price_low"] = min(coin["price_low"], obs.price)

    def _advance(self, coin: dict[str, Any], now: float) -> None:
        lanes, age = coin["lanes"], now - coin["started_at"]
        if coin["running"]:
            if age >= NO_ENTRY_SEC and not any(x["cycle"] or x["cycles"] for x in lanes.values()):
                coin["broken"] = True
                self.stop(coin["id"])
            elif "price_start" in coin:
                for hour in MARKS_H:
                    if age >= hour * 3600 and str(hour) not in coin["marks"]:
                        self._mark(coin, hour)
                if age >= MAX_SEC:
                    self.stop(coin["id"])
        if coin["running"] or any(x["cycle"] for x in lanes.values()):
            return
        self.coins.remove(coin)
        if str(JUDGE_H) in coin["marks"]:
            self.results = [*self.results, self._result(coin)][-MAX_RESULTS:]
        else:
            self.discarded += 1
        self._save()

    def _mark(self, coin: dict[str, Any], hour: int) -> None:
        """Every method's result as if it closed right now, with full exit costs."""
        out = {}
        for key, lane in coin["lanes"].items():
            cycle, scale = lane["cycle"], 100 / coin["size_sol"]
            out[key] = {"net": round(self._equity(coin, lane) * scale, 4),
                        "fees": round((lane["fees"] + (cycle.gross_fee_sol if cycle else 0)) * scale, 4),
                        "costs": round((lane["costs"] + (self._cost(cycle) if cycle else 0)) * scale, 4),
                        "moves": lane["rebalances"] + (cycle.rebalances if cycle else 0),
                        "gaps": lane["excluded"] + bool(cycle and "observation_gap" in cycle.flags),
                        "exit": lane["last_exit"]}
        price = self._latest[coin["id"]].price if coin["id"] in self._latest else coin["price_start"]
        coin["marks"][str(hour)] = {"methods": out, "price_pct": round(100 * (price / coin["price_start"] - 1), 3),
                                    "low_pct": round(100 * (coin["price_low"] / coin["price_start"] - 1), 3)}

    @staticmethod
    def _result(coin: dict[str, Any]) -> dict[str, Any]:
        judge = coin["marks"][str(JUDGE_H)]
        return {
            "symbol": coin["info"]["symbol"], "pool": coin["info"]["pool"], "token_mint": coin["info"]["token_mint"],
            "started_at": coin["started_at"], "tax_verified": coin["info"]["tax_pct"] is not None,
            "features": coin["features"], "price_4h_pct": judge["price_pct"], "low_4h_pct": judge["low_pct"],
            "methods": {k: {"marks": {h: m["methods"][k]["net"] for h, m in coin["marks"].items()},
                            "fees_pct": v["fees"], "costs_pct": v["costs"], "moves": v["moves"], "gaps": v["gaps"],
                            "last_exit": v["exit"]} for k, v in judge["methods"].items()}}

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
            coin.update(features=f, started_at=now, seen_at=now, marks={}, sampled_at=1e12)  # No curves: they are not shown.
            self.picks += 1
            self.note = ""
            self._save()

    # ---- view ----------------------------------------------------------
    def _counted(self) -> list[dict[str, Any]]:
        """Finished coins, and running ones from their 4-hour mark on."""
        return [*self.results, *(self._result(c) for c in self.coins if str(JUDGE_H) in c.get("marks", {}))]

    def coin_rows(self) -> list[dict[str, Any]]:
        """Every judged coin with all its methods, newest first."""
        with self._lock:
            return sorted(self._counted(), key=lambda r: r["started_at"], reverse=True)[:500]

    def view(self, now: float | None = None) -> dict[str, Any]:
        with self._lock:
            base = super().view(now)
            extra = {c["id"]: {"features": c.get("features"), "calm": is_calm(c["features"]) if c.get("features") else None,
                               "net_4h_pct": ((c.get("marks") or {}).get(str(JUDGE_H)) or {}).get("methods", {}).get("base", {}).get("net")}
                     for c in self.coins}
            counted = self._counted()
            return {"enabled": self.enabled, "running": [{**c, **extra[c["id"]]} for c in base["coins"]],
                    "error": self.error, "feed_error": self.feed.error, "note": self.note, "discarded": self.discarded,
                    "trials": len(counted), "archived": len(self.archive), "size_sol": SIZE_SOL,
                    "max_coins": self.MAX_COINS, "evaluation": evaluate(counted)}

    def report(self) -> str:
        view = self.view()
        ev, why, rule = view["evaluation"], view["evaluation"]["why"], view["evaluation"]["rule"]

        def stats(s: dict[str, Any]) -> str:
            return f"n={s['n']}" + (f", win {s['win_pct']}%, median {s['median_pct']:+.2f}%, mean {s['mean_pct']:+.2f}%" if s["n"] else "")

        def coin(r: dict[str, Any]) -> str:
            base, shown = r["methods"]["base"], ", ".join(f"{k} {v:g}" for k, v in r["features"].items() if v is not None)
            return (f"- {r['symbol']} 4h " + " ".join(f"{k} {_net(r, k):+.2f}" for k in METHODS)
                    + f" | base by hour {', '.join(f'{h}h {v:+.2f}' for h, v in base['marks'].items())}, fees {base['fees_pct']:.2f}%, "
                    f"costs {base['costs_pct']:.2f}%, {base['moves']} moves, {base['gaps']} gaps, last exit: {base['last_exit'] or 'none'} | price "
                    f"{r['price_4h_pct']:+.1f}%, low {r['low_4h_pct']:+.1f}%, tax {'verified' if r['tax_verified'] else 'unverified'} | {shown}")

        def rule_lines() -> list[str]:
            if not rule or rule["status"] == "none":
                return [f"- {'No profitable rule among the first coins' if rule else f'Needs {TARGET_COINS} coins'}"]
            trait = f"{rule['feature']} {'<' if rule['side'] == 'low' else '>='} {rule['limit']:g}" if rule["feature"] else "any coin"
            return [f"- {rule['status']}: {rule['method']} on {trait}, best of {rule['tried']} tries",
                    f"- First coins (flattering): {stats(rule['found'])}", f"- New coins (fair): {stats(rule['fresh'])}, p={rule['p']}"]

        with self._lock:
            latest = sorted(self._counted(), key=lambda r: r["started_at"], reverse=True)[:80]
        return "\n".join([
            "# Model Study report (paper only)",
            f"Base: {SIZE_SOL} SOL, {', '.join(f'{k}={v}' for k, v in MODEL.items())}",
            f"Coins at 4h: {ev['coins']} of {TARGET_COINS}. Discarded {view['discarded']}, older series {view['archived']}. "
            f"Study {'on' if self.enabled else 'off'}. Feed: {self.feed.error or 'ok'}. "
            f"RPC calls today {self.feed.usage.get('calls', 0)}. {view['note']}",
            f"Base at 4h: {stats(ev['overall'])}. Mean without the best 3: {ev['mean_without_best3_pct']}",
            *([f"Why (medians): fees {why['fees_pct']:+.2f}%, price effect {why['price_loss_pct']:+.2f}%, costs -{why['costs_pct']:.2f}%, "
               f"coin price {why['price_pct']:+.2f}%. Lost {why['lost']}, of which {why['lost_price_down']} fell in price"] if why else []),
            "", "## Rule", *rule_lines(),
            "", "## Methods, same coins",
            *(f"- {m['key']} ({m['name']}): {stats(m)}, vs base {m['vs_base_pct']}, {m['verdict']} (p={m['p']}) | "
              + "; ".join(f"{h['h']}h {stats(h)}" for h in m["hours"]) for m in ev["methods"]),
            "", "## Traits at entry against the base result",
            *(f"- {p['name']}: {p['verdict']} (rho={p['rho']}, p={p['p']}) | "
              + " | ".join(f"{t['from']:g}..{t['to']:g}: {stats(t)}" for t in p["thirds"]) for p in ev["patterns"]),
            "", "## Running", *([f"- {c['symbol']} " + " ".join(f"{x['key']} {100 * x['net_sol'] / c['size_sol']:+.2f}" for x in c["lanes"])
                                 for c in view["running"]] or ["- none"]),
            "", "## Coins, newest first", *(map(coin, latest) if latest else ["- none yet"]), ""])

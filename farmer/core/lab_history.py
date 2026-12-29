"""Compile every coin the Coin Lab ever tested into one comparison of the methods (read-only).

The source is the paper journal, so coins that were removed from the lab still count. Running coins come from the
lab itself, valued as if they closed now. A token counts once, with its longest run, because a second run on the
same coin is not new evidence. Runs whose fees were not read from the chain are listed but never compared: they
miss the trades between two reads, which is most of what a 1-bin position earns.
"""
from __future__ import annotations

from collections import defaultdict
from statistics import mean, median
from typing import Any

from .coin_lab import HOLDS, VARIANTS
from .model_study import paired_p

METHODS = (*VARIANTS, "auto")
LANES = (*METHODS, *HOLDS)
MIN_HOURS = 1.0       # Shorter runs say more about the first minutes than about the method.
MIN_COINS = 10


def _run(rows: list[dict[str, Any]]) -> dict[str, Any]:
    first, size = rows[0], float(rows[0]["initial_sol"])
    lanes: dict[str, dict[str, float]] = {k: {"net": 0.0, "fees": 0.0} for k in METHODS}
    for r in rows:
        lane = lanes.setdefault(r["variant"], {"net": 0.0, "fees": 0.0})
        lane["net"] += 100 * r["pnl_sol"] / size
        lane["fees"] += 100 * (r.get("gross_fee_sol") or 0.0) / size
    start, end = min(r["opened_at"] for r in rows), max(r["closed_at"] for r in rows)
    return {"id": first["lab_id"], "symbol": first["symbol"], "pool": first["pool"], "token_mint": first["token_mint"],
            "size_sol": size, "running": False, "started_at": start, "hours": round((end - start) / 3600, 2),
            "measured": all(r.get("measured") for r in rows), "lanes": lanes}


def _live(coin: dict[str, Any]) -> dict[str, Any]:
    scale = 100 / coin["size_sol"]
    lanes = {x["key"]: {"net": scale * x["net_sol"], "fees": scale * x["fees_sol"]} for x in (*coin["lanes"], *coin["holds"])}
    # A stopped coin keeps its last reading, so its clock must not run on.
    end = coin["observed_at"] or coin["started_at"]
    return {**{k: coin[k] for k in ("id", "symbol", "pool", "token_mint", "size_sol", "running", "started_at", "measured")},
            "hours": round(max(0.0, end - coin["started_at"]) / 3600, 2), "lanes": lanes}


def verdict(nets: list[float]) -> str:
    if len(nets) < MIN_COINS:
        return "too few coins"
    p, side = paired_p(nets), "profit" if median(nets) > 0 else "loss"
    # Nine methods are looked at together, so a one in twenty result is only a hint.
    return f"clear {side}" if p < 0.005 else f"leaning {side}" if p < 0.05 else "unclear"


def compile_runs(journal: list[dict[str, Any]], live: list[dict[str, Any]]) -> dict[str, Any]:
    shown = {c["id"] for c in live}
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in journal:
        if r.get("variant") in LANES and r.get("lab_id") not in shown and r.get("initial_sol"):
            groups[r["lab_id"]].append(r)
    runs = [_live(c) for c in live] + [_run(rows) for rows in groups.values()]
    runs.sort(key=lambda r: (r["running"], r["started_at"]), reverse=True)

    longest: dict[str, dict[str, Any]] = {}
    for r in runs:
        r["counted"] = False
        if r["measured"] and r["hours"] >= MIN_HOURS and r["hours"] > longest.get(r["token_mint"], {"hours": 0})["hours"]:
            longest[r["token_mint"]] = r
    counted = list(longest.values())
    for r in counted:
        r["counted"] = True

    methods = []
    for key in METHODS:
        nets = [r["lanes"][key]["net"] for r in counted]
        methods.append({
            "key": key, "n": len(nets), "verdict": verdict(nets),
            **({"win_pct": round(100 * sum(v > 0 for v in nets) / len(nets)), "median_pct": round(median(nets), 3),
                "mean_pct": round(mean(nets), 3), "worst_pct": round(min(nets), 3),
                "fees_pct": round(median(r["lanes"][key]["fees"] for r in counted), 3),
                "best_on": sum(key != "auto" and nets[i] > 0 and nets[i] == max(r["lanes"][k]["net"] for k in VARIANTS)
                               for i, r in enumerate(counted))} if nets else {})})
    methods.sort(key=lambda m: m.get("median_pct", 0), reverse=True)
    return {"methods": methods, "coins": len(counted), "min_coins": MIN_COINS, "min_hours": MIN_HOURS,
            "unmeasured": sum(not r["measured"] for r in runs),
            "short": sum(r["measured"] and r["hours"] < MIN_HOURS for r in runs),
            "runs": [{**{k: v for k, v in r.items() if k != "lanes"},
                      "nets": {k: round(x["net"], 3) for k, x in r["lanes"].items()},
                      "fees": {k: round(x["fees"], 3) for k, x in r["lanes"].items()}} for r in runs[:300]]}


def cycles(journal: list[dict[str, Any]], coin_id: str) -> list[dict[str, Any]]:
    """Closed positions of one coin, newest first."""
    rows = [r for r in journal if r.get("lab_id") == coin_id and r.get("variant") in LANES and r.get("initial_sol")]
    return [{"lane": r["variant"], "opened_at": r["opened_at"], "closed_at": r["closed_at"],
             "net_pct": round(100 * r["pnl_sol"] / r["initial_sol"], 3),
             "fees_pct": round(100 * (r.get("gross_fee_sol") or 0) / r["initial_sol"], 3),
             "costs_pct": round(100 * sum(r.get(k) or 0 for k in (
                 "priority_and_tx_fee_sol", "exit_slippage_sol", "transfer_tax_sol", "rent_friction_sol",
                 "bin_array_rent_sol")) / r["initial_sol"], 3),
             "moves": r.get("rebalance_count") or 0, "reason": r.get("close_reason") or ""} for r in reversed(rows)][:300]


def report(view: dict[str, Any]) -> str:
    h = view["history"]

    def line(m: dict[str, Any]) -> str:
        if not m["n"]:
            return f"- {m['key']}: no coins"
        return (f"- {m['key']}: median {m['median_pct']:+.2f}%, mean {m['mean_pct']:+.2f}%, win {m['win_pct']}%, worst "
                f"{m['worst_pct']:+.2f}%, fees {m['fees_pct']:.2f}%, best on {m['best_on']}, {m['verdict']}")

    return "\n".join([
        "# Coin Lab report (paper only)",
        f"Compared: {h['coins']} tokens, longest run each, at least {h['min_hours']:g}h, fees read from the chain. "
        f"Left out: {h['unmeasured']} runs with estimated fees, {h['short']} too short. Feed: {view['feed_error'] or 'ok'}.",
        "The best fixed method is picked in hindsight, so it flatters. AUTO only used the past.",
        "", "## Methods across coins", *map(line, h["methods"]),
        "", "## Coins", *([f"- {r['symbol']} {r['pool']} {r['hours']:.1f}h {'running' if r['running'] else 'done'}"
                           f"{'' if r['counted'] else ' (not compared)'}: "
                           + ", ".join(f"{k} {v:+.2f}" for k, v in r["nets"].items()) for r in h["runs"][:60]] or ["- none"]), ""])

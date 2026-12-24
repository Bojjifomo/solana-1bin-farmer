"""Live rehearsal: walk the real opening path up to the signature, then stop.

The executor builds the real transaction and asks the chain to simulate it. Nothing is signed or sent: the
executor never loads a key with `--dry-run`, and this module refuses to run without that flag.
"""
from __future__ import annotations

import os
import re
import time
from typing import Any, Callable

from . import api, node_bridge
from .coin_lab import router_swap_cost
from .paper_sim import CostModel, finite, quote_price_sol

ADDRESS = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
RENT_AND_GAS_SOL = 0.0619  # What the executor asks for on top of the deposit.


def simulate_open(pool: str, owner: str, size_sol: float, bins: int, farmer: dict[str, Any]) -> dict[str, Any]:
    args = ["--action", "open_bid", "--pool", pool, "--sol", str(size_sol), "--bins", str(bins),
            "--slippage", str(farmer.get("meteora_slippage_pct", 0.0)),
            "--priority", str(farmer.get("meteora_priority_fee_sol", 0.00001)), "--dry-run", "--owner", owner]
    if "--live" in args or "--dry-run" not in args:
        raise RuntimeError("Rehearsal must stay a dry run")
    return node_bridge.run_executor(args, timeout=60)


def rehearse(row: dict[str, Any], size_sol: float, cfg: dict[str, Any], owner: str = "",
             simulate: Callable = simulate_open, quote: Callable = router_swap_cost,
             pool_meta: Callable = api.get_pool) -> dict[str, Any]:
    if os.environ.get("FARMER_OFFLINE") == "1":
        raise ValueError("The rehearsal needs a live connection")
    if not finite(size_sol) or not 0.01 <= size_sol <= 100:
        raise ValueError("Size must be between 0.01 and 100 SOL")
    if owner and not ADDRESS.fullmatch(owner):
        raise ValueError("That is not a public wallet address. Never paste a private key here.")
    farmer, steps = cfg.get("farmer") or {}, []

    def run(name: str, work: Callable[[], tuple[str, str]]) -> None:
        started = time.monotonic()
        try:
            status, detail = work()
        except Exception as exc:
            status, detail = "fail", f"{type(exc).__name__}: {exc}"
        steps.append({"name": name, "status": status, "ms": round(1000 * (time.monotonic() - started)), "detail": detail})

    def install():
        ok, reason = node_bridge.executor_ready()
        return ("ok" if ok else "fail"), reason

    def rpc():
        own = bool(os.environ.get("SOLANA_RPC_URL") or os.environ.get("HELIUS_API_KEY"))
        return ("ok", "Own RPC is set") if own else ("warn", "Using the public RPC. It is rate limited, so set SOLANA_RPC_URL or HELIUS_API_KEY.")

    wallet: dict[str, Any] = {}

    def funds():
        wallet.update(node_bridge.wallet_status())
        if not wallet.get("ok"):
            return "fail", str(wallet.get("error") or "Wallet check failed")
        if not wallet.get("configured"):
            return "warn", "No trading wallet is set, so live opens cannot run yet"
        need = size_sol + RENT_AND_GAS_SOL
        short = float(wallet.get("balanceSol") or 0) < need
        return ("fail", f"Balance is below the {need:.4f} SOL this open needs") if short else ("ok", "Balance covers deposit, rent and gas")

    chain: dict[str, Any] = {}

    def read():
        chain.update(node_bridge.inspect_active_bin(row["pool"], radius=3))
        if not chain.get("ok"):
            return "fail", str(chain.get("error") or "Pool read failed")
        return "ok", f"Active bin {chain['activeBinId']}, fee {chain['effectiveFeePct']:.2f}%, {(chain.get('rpc') or {}).get('calls', '?')} RPC calls"

    def build():
        who = owner or wallet.get("pubkey")
        if not who:
            return "skip", "Needs a wallet. Enter any public address that holds SOL."
        res = simulate(row["pool"], who, size_sol, int(farmer.get("default_bins", 1)), farmer)
        if not res.get("ok"):
            reason = str(res.get("error") or "Simulation failed")
            return "fail", "The executor timed out or gave no answer" if reason == "confirmation_unknown" else reason
        return "ok", f"The chain accepts this open, {(res.get('rpc') or {}).get('calls', '?')} RPC calls"

    def exit_route():
        meta, sol_is_x = pool_meta(row["pool"]), bool(row.get("sol_is_x"))
        price = quote_price_sol(meta.get("current_price"), sol_is_x)
        decimals = (meta.get("token_y" if sol_is_x else "token_x") or {}).get("decimals")
        if not price or not isinstance(decimals, int):
            return "skip", "No token price or decimals for this pool"
        cost = quote(row["token_mint"], size_sol / price, decimals, price)
        if cost is None:
            return "fail", "Jupiter gave no usable quote, so selling back could fail"
        limit = float(farmer.get("jupiter_slippage_pct", 3.0))
        return ("warn" if cost > limit else "ok"), f"Selling back costs {max(0.0, cost):.2f}% now, your slippage limit is {limit:.2f}%"

    for name, work in (("Executor installed", install), ("RPC", rpc), ("Wallet", funds), ("Read pool", read),
                       ("Build and simulate open", build), ("Exit route", exit_route)):
        run(name, work)
        if name == "Executor installed" and steps[-1]["status"] == "fail":
            break
    slow, model = next((s for s in steps if s["name"].startswith("Build") and s["status"] == "ok"), None), CostModel.from_config(cfg)
    if slow:
        late = slow["ms"] / 1000 > model.lag_min_sec
        steps.append({"name": "Speed against paper", "status": "warn" if late else "ok", "ms": slow["ms"],
                      "detail": f"Preparing took {slow['ms'] / 1000:.1f}s. Paper assumes {model.lag_min_sec:.0f} to {model.lag_max_sec:.0f}s from decision to landing."})
    return {"ts": time.time(), "symbol": row.get("symbol"), "pool": row["pool"], "size_sol": size_sol, "steps": steps}

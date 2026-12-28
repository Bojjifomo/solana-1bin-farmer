"""Microstructure-honest paper fills for 1-bin Meteora DLMM cycles (pure, zero I/O).

Conventions
  - Bin ids are normalized so a higher id always means a higher token price in SOL.
    SOL-as-X pools therefore use the negated on-chain id.
  - Prices are SOL per token. A bin trades at one constant price until it is exhausted.

Fee model
  A bin converts pro rata across its owners. With capital C beside observed depth D the
  owned share is C/(D+C). A full crossing trades D+C, so the owned volume is exactly C.
  A partial move only credits the observed change in the bin's composition, diluted by
  D/(D+C). Volume that traded back and forth between two observations cannot be seen, so
  it is reported as `unscored_chatter_sol` and never credited.
  A feed that also reads the bin's own fee counter removes that blind spot. The fee is then the
  measured one, plus what our own capital added to the trade, shared pro rata as above.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import asdict, dataclass, field
from typing import Any

from .math1bin import evaluate_limits

BINS_PER_ARRAY = 70
BIN_ARRAY_RENT_SOL = 0.07143744  # @meteora-ag/dlmm BIN_ARRAY_FEE, never refunded to the LP
DUST_SOL = 1e-6
INPUT_ONLY, ONLY_Y = 0, 1        # @meteora-ag/dlmm CollectFeeMode
PROFIT_EXIT_MODES = (
    "mtm_tsl5",
    "mtm_tp_only",
    "sol_tsl5",
    "sol_tsl10",
    "sol_tp_only",
    "sol_tp_fastwin",
    "sol_tp_adapt120",
    "sol_tp_adapt180",
    "sol_tp_adapt240",
)
OOR_POLICIES = (
    "sym_1",
    "sym_2",
    "asym_b1_a3",
    "asym_b1_a4",
    "asym_b1_a6",
    "asym_b1_hold",
)

# Flags that make a finished cycle unusable as evidence. Other flags are informational.
EXCLUDING_FLAGS = frozenset({
    "fee_unobserved", "observation_gap", "exit_depth_missing", "bin_array_unknown", "replay_mismatch",
})


def finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


@dataclass(frozen=True)
class CostModel:
    """`1.0` is the realistic ledger, `1.5` the pessimistic one."""
    label: str = "1.0"
    multiplier: float = 1.0
    lag_min_sec: float = 6.0
    lag_max_sec: float = 12.0
    base_fee_only: bool = False
    network_sol: float = 0.000005
    meteora_priority_sol: float = 0.00001
    jupiter_priority_sol: float = 0.00001
    jupiter_slippage_pct: float = 3.0
    rent_reserve_sol: float = 0.0419
    rent_apr_pct: float = 10.0
    max_gap_sec: float = 120.0

    @classmethod
    def from_config(cls, cfg: dict[str, Any], label: str = "1.0") -> "CostModel":
        farmer, micro, arena = (cfg.get(k) or {} for k in ("farmer", "microstructure", "arena"))
        low, high = float(arena.get("lag_min_sec", 6)), float(arena.get("lag_max_sec", 12))
        stress = label != "1.0"
        return cls(
            label=label, multiplier=1.5 if stress else 1.0, base_fee_only=stress,
            lag_min_sec=high if stress else low, lag_max_sec=high,
            network_sol=float(micro.get("base_network_sol", 0.000005)),
            meteora_priority_sol=float(farmer.get("meteora_priority_fee_sol", 0.00001)),
            jupiter_priority_sol=float(farmer.get("jupiter_priority_fee_sol", 0.00001)),
            jupiter_slippage_pct=float(farmer.get("jupiter_slippage_pct", 3.0)),
            rent_reserve_sol=float(micro.get("rent_reserve_sol", 0.0419)),
            rent_apr_pct=float(micro.get("rent_carry_apr_pct", 10)),
            max_gap_sec=float(arena.get("max_gap_sec", 120)),
        )

    def lag(self, seed: str) -> float:
        """Deterministic delay for one leg, so a restart cannot reroll a bad landing."""
        unit = int.from_bytes(hashlib.sha256(seed.encode()).digest()[:8], "big") / 2**64
        return self.lag_min_sec + unit * (self.lag_max_sec - self.lag_min_sec)


@dataclass(frozen=True)
class Observation:
    ts: float
    pool: str
    token_mint: str
    active_bin: int
    price: float
    bin_step_bps: int
    sol_is_x: bool = False
    base_fee_pct: float | None = None
    effective_fee_pct: float | None = None
    protocol_fee_pct: float | None = None
    fee_mode: int | None = None
    tax_pct: float | None = None
    volume_30m_sol: float | None = None
    bins: dict[int, dict[str, float]] | None = None  # normalized id -> {"sol", "total"}
    verified: bool = False
    swap_cost_pct: float | None = None  # Token to SOL loss against `price`, from an executable router quote

    def bin_price(self, bin_id: int) -> float:
        return self.price * (1 + self.bin_step_bps / 10_000) ** (bin_id - self.active_bin)

    def lp_rate(self, base_only: bool) -> float | None:
        """LP fee per unit of converted value, after the protocol share."""
        fee = self.base_fee_pct if base_only else self.effective_fee_pct
        if fee is None or self.protocol_fee_pct is None:
            return None
        return max(0.0, fee) / 100 * max(0.0, 1 - self.protocol_fee_pct / 100)

    def counters(self, bin_id: int) -> dict[str, int] | None:
        """The bin's fee counters, when the feed reads them (see `chain_feed`)."""
        row = (self.bins or {}).get(bin_id) or {}
        return {k: row[k] for k in ("supply", "fee_sol", "fee_tok", "unit")} if "supply" in row else None

    def depth(self, bin_id: int) -> float | None:
        row = (self.bins or {}).get(bin_id)
        return row["total"] if row else None


def normalize_bins(rows: Any, sol_is_x: bool) -> dict[int, dict[str, float]] | None:
    sign = -1 if sol_is_x else 1
    out: dict[int, dict[str, float]] = {}
    for row in rows or []:
        if not isinstance(row, dict) or not isinstance(row.get("binId"), int):
            continue
        sol, total = finite(row.get("solAmt")), finite(row.get("totalSolEq"))
        if sol is None or total is None or sol < 0 or total < 0:
            continue
        out[sign * row["binId"]] = {"sol": min(sol, total), "total": total}
    return out or None


def observation_from_chain(chain: dict[str, Any], *, pool: str, token_mint: str, bin_step_bps: int,
                           now: float, fee_mode: Any = None, tax_pct: float | None = None,
                           volume_30m_sol: float | None = None) -> Observation | None:
    """Build a verified observation, or None when identity, price or depth is unusable."""
    if (not isinstance(chain, dict) or not chain.get("ok") or chain.get("pool") != pool
            or chain.get("tokenMint") != token_mint or chain.get("binStep") != bin_step_bps
            or not isinstance(chain.get("activeBinId"), int)):
        return None
    sol_is_x = bool(chain.get("solIsX"))
    raw, seen = finite(chain.get("activePrice")), finite(chain.get("observedAt"))
    bins = normalize_bins(chain.get("bins"), sol_is_x)
    active = -chain["activeBinId"] if sol_is_x else chain["activeBinId"]
    if not raw or raw <= 0 or not seen or seen > now + 5 or not bins or active not in bins:
        return None
    return Observation(
        ts=seen, pool=pool, token_mint=token_mint, active_bin=active,
        price=1 / raw if sol_is_x else raw, bin_step_bps=bin_step_bps, sol_is_x=sol_is_x,
        base_fee_pct=finite(chain.get("baseFeePct")), effective_fee_pct=finite(chain.get("effectiveFeePct")),
        protocol_fee_pct=finite(chain.get("protocolFeePct")),
        fee_mode=fee_mode if fee_mode in (INPUT_ONLY, ONLY_Y) and not isinstance(fee_mode, bool) else None,
        tax_pct=tax_pct, volume_30m_sol=volume_30m_sol, bins=bins, verified=True)


def observation_from_row(row: dict[str, Any]) -> Observation | None:
    """Reuse a verified screener row (scan cadence) without another RPC call."""
    if (not row.get("depth_verified") or not row.get("oldest_observation")
            or not isinstance(row.get("active_bin_id"), int) or not finite(row.get("price_sol"))):
        return None
    sol_is_x = bool(row.get("sol_is_x"))
    bins = normalize_bins(row.get("bins_depth"), sol_is_x)
    active = -row["active_bin_id"] if sol_is_x else row["active_bin_id"]
    if not bins or active not in bins:
        return None
    return Observation(
        ts=float(row["oldest_observation"]), pool=row["pool"], token_mint=row["token_mint"], active_bin=active,
        price=float(row["price_sol"]), bin_step_bps=int(row["bin_step_bps"]), sol_is_x=sol_is_x,
        base_fee_pct=finite(row.get("onchain_base_fee_pct")), effective_fee_pct=finite(row.get("effective_fee_pct")),
        protocol_fee_pct=finite(row.get("protocol_fee_pct")), tax_pct=finite(row.get("tax_pct")),
        bins=bins, verified=True)


def quote_price_sol(current_price: Any, sol_is_x: bool) -> float | None:
    """Meteora's `current_price` quotes token X in token Y. Convert it to SOL per token."""
    price = finite(current_price)
    if price is None or price <= 0:
        return None
    return 1 / price if sol_is_x else price


def bin_from_anchor(price: float, anchor_price: float, anchor_bin: int, bin_step_bps: int) -> int:
    """Absolute bin id. Rounding against a fixed anchor cannot lose slow drift."""
    return anchor_bin + round(math.log(price / anchor_price) / math.log1p(bin_step_bps / 10_000))


def update_trend_ema(ema: float | None, last_ts: float, price: float, ts: float, window_min: float) -> float:
    """Causal time-weighted EMA of SOL price. Works cleanly on regular or irregular tick spacing."""
    if ema is None or ema <= 0 or window_min <= 0 or last_ts <= 0 or ts <= last_ts:
        return price
    alpha = 1.0 - math.exp(-(ts - last_ts) / (window_min * 60.0))
    return ema + alpha * (price - ema)


def is_bear_trend(price: float, ema: float | None, bear_ema_drop_pct: float | None) -> bool:
    """True when price is at least `bear_ema_drop_pct` % below its causal EMA. >= 100 or <= 0/None disables."""
    if bear_ema_drop_pct is None or bear_ema_drop_pct <= 0 or bear_ema_drop_pct >= 100 or not ema or ema <= 0:
        return False
    return 100.0 * (1.0 - price / ema) >= bear_ema_drop_pct


def is_peak_drawdown(pnl_pct: float, peak_pnl_pct: float, peak_dd_pct: float | None) -> bool:
    """True when cycle equity has dropped >= `peak_dd_pct` % from its peak equity. >= 100 or <= 0/None disables."""
    if peak_dd_pct is None or peak_dd_pct <= 0 or peak_dd_pct >= 100:
        return False
    peak_base = 100.0 + max(0.0, peak_pnl_pct)
    if peak_base <= 0:
        return False
    return 100.0 * (max(0.0, peak_pnl_pct) - pnl_pct) / peak_base >= peak_dd_pct


def is_risk_exit(close_reason: str | None) -> bool:
    """True when a cycle closed due to a defensive risk/trend stop rather than a clean profit harvest."""
    reason = str(close_reason or "")
    return reason.startswith(("SL hit", "Bear trend", "Peak drawdown", "Anti-freefall", "crowding_exit"))


def profit_exit_rules(params: dict[str, Any]) -> tuple[bool, float | None, float | None]:
    """Resolve (sol_only_profit_exit, tsl_trigger_pct, tsl_drop_pct) from cycle params."""
    mode = params.get("profit_exit_mode")
    trig = params.get("trailing_stop_trigger_pct")
    drop = params.get("trailing_stop_drop_pct")
    if mode == "mtm_tp_only":
        return False, None, None
    if mode == "sol_tsl5":
        return True, trig, drop
    if mode == "sol_tsl10":
        return True, trig, 10.0 if drop is not None else None
    if mode in ("sol_tp_only", "sol_tp_fastwin", "sol_tp_adapt120", "sol_tp_adapt180", "sol_tp_adapt240"):
        return True, None, None
    return False, trig, drop


def reentry_cooldown_sec(
    params: dict[str, Any],
    base_cooldown_sec: float,
    last_net_sol: float | None,
    last_reason: str | None = None,
) -> float:
    """Outcome-adaptive re-entry cooldown: fast re-entry after clean wins, extended cooldown after losses/risk exits."""
    if last_net_sol is None:
        return base_cooldown_sec
    mode = params.get("profit_exit_mode")
    clean_win = last_net_sol > 0 and not is_risk_exit(last_reason)
    if mode == "sol_tp_fastwin":
        return 60.0 if clean_win else base_cooldown_sec
    if mode == "sol_tp_adapt120":
        return 60.0 if clean_win else max(base_cooldown_sec, 120.0 * 60.0)
    if mode == "sol_tp_adapt180":
        return 60.0 if clean_win else max(base_cooldown_sec, 180.0 * 60.0)
    if mode == "sol_tp_adapt240":
        return 60.0 if clean_win else max(base_cooldown_sec, 240.0 * 60.0)
    return base_cooldown_sec


def fee_asset(side: str, fee_mode: int | None, sol_is_x: bool) -> str:
    """Asset the LP receives. `side` is the LP's side: `buy` means the pool took tokens in.

    Unknown modes fall back to input-token fees, which leave bid fees exposed to the token.
    """
    if fee_mode == ONLY_Y:
        return "tok" if sol_is_x else "sol"
    return "tok" if side == "buy" else "sol"


def oor_policy_rules(params: dict[str, Any]) -> tuple[int, int, int | None, bool]:
    """Resolve (flip_bins, recenter_bid_bins, recenter_ask_bins, count_recenter_ask).

    `recenter_ask_bins=None` disables chasing ASK_TOKEN downward on pullbacks.
    When `oor_policy` is unset or `sym_*`, preserves legacy symmetric `min_oos_bins` behavior.
    """
    policy = params.get("oor_policy")
    if policy == "sym_1":
        return 1, 1, 1, False
    if policy == "sym_2":
        return 2, 2, 2, False
    if policy == "asym_b1_a3":
        return 2, 1, 3, True
    if policy == "asym_b1_a4":
        return 2, 1, 4, True
    if policy == "asym_b1_a6":
        return 2, 1, 6, True
    if policy == "asym_b1_hold":
        return 2, 1, None, True
    base = max(1, int(params.get("min_oos_bins", 1)))
    return base, base, base, False


def detect_oor(
    side: str,
    active: int,
    lower: int,
    upper: int,
    min_oos_bins: int,
    offset: int = 1,
    *,
    recenter_bid_bins: int | None = None,
    recenter_ask_bins: int | None = -1,
) -> str | None:
    """Same rule the live engine uses, so a locked preset keeps its meaning.

    `offset` is how many bins away from the active bin the position was placed. Live always uses 1.
    `recenter_bid_bins` / `recenter_ask_bins` allow asymmetric recentering; `-1` inherits `min_oos_bins`,
    and `recenter_ask_bins=None` holds ASK_TOKEN without chasing downward.
    """
    shift = max(1, min_oos_bins)
    bid_shift = shift if recenter_bid_bins is None else max(1, recenter_bid_bins)
    ask_shift = shift if recenter_ask_bins == -1 else (None if recenter_ask_bins is None else max(1, recenter_ask_bins))
    if side == "BID_SOL":
        if active <= lower - (shift - 1):
            return "TO_ASK"
        return "RECENTER_BID" if active >= upper + offset + bid_shift else None
    if active >= upper + (shift - 1):
        return "TO_BID"
    if ask_shift is None:
        return None
    return "RECENTER_ASK" if active <= lower - offset - ask_shift else None


def wall_metrics(obs: Observation) -> dict[str, Any]:
    target, second, third = (obs.depth(obs.active_bin - i) for i in (1, 2, 3))
    active = (obs.bins or {}).get(obs.active_bin)
    wall = air = None
    if target and second is not None and third is not None:
        wall = (second + third) / target
        air = wall < 1 or min(second, third) < target * 0.1
    near = [b["total"] for i, b in (obs.bins or {}).items() if i != obs.active_bin]
    return {
        "wall_ratio": wall, "air_pocket": air, "active_bin_tvl": active["total"] if active else None,
        "bin0_skew": 100 * active["sol"] / active["total"] if active and active["total"] > 0 else None,
        "crowding_ratio": active["total"] / (sum(near) / len(near)) if active and near and sum(near) else None,
    }


def exit_quote(tokens: float, obs: Observation, slippage_pct: float, multiplier: float = 1.0) -> dict[str, Any]:
    """Sell through this pool: route fee first, then walk the observed SOL bins.

    A fee monopoly means there is no cheaper liquid venue, so the exit pays this pool's own fee.
    Depth beyond the inspected window is assumed to clear one bin lower with full slippage.
    """
    value = max(0.0, tokens) * obs.price
    if value <= 0:
        return {"value": 0.0, "route_fee": 0.0, "impact": 0.0, "cost": 0.0, "depth": "none_needed"}
    if obs.swap_cost_pct is not None:
        # A quote better than this pool's price is not credited: it can vanish before landing.
        cost = min(value, value * max(0.0, obs.swap_cost_pct) / 100 * multiplier)
        return {"value": value, "route_fee": 0.0, "impact": cost, "cost": cost, "depth": "quoted"}
    fee_pct = obs.effective_fee_pct if obs.effective_fee_pct is not None else obs.base_fee_pct
    route_fee = value * min(100.0, max(0.0, fee_pct or 0.0)) / 100
    left = tokens * (1 - route_fee / value)
    if not obs.bins or fee_pct is None:
        impact, status = (value - route_fee) * slippage_pct / 100, "missing"
    else:
        proceeds, status, lowest = 0.0, "observed", obs.active_bin
        for bin_id in sorted((b for b in obs.bins if b <= obs.active_bin), reverse=True):
            price, lowest = obs.bin_price(bin_id), bin_id
            sold = min(left, obs.bins[bin_id]["sol"] / price)
            proceeds += sold * price
            left -= sold
            if left <= 0:
                break
        if left > 0:
            proceeds += left * obs.bin_price(lowest - 1) * (1 - slippage_pct / 100)
            status = "exhausted"
        impact = max(0.0, value - route_fee - proceeds)
    raw = route_fee + impact
    cost = min(value, raw * multiplier)
    scale = cost / raw if raw else 0.0
    return {"value": value, "route_fee": route_fee * scale, "impact": impact * scale, "cost": cost, "depth": status}


def bin_array_rent(obs: Observation, bins: list[int]) -> tuple[float, bool]:
    """(non-refundable rent, known). Known only when depth was observed for that array."""
    if not obs.bins:
        return 0.0, False
    sign = -1 if obs.sol_is_x else 1
    needed = {sign * b // BINS_PER_ARRAY for b in bins}
    funded = {sign * b // BINS_PER_ARRAY for b, row in obs.bins.items() if row["total"] > 0}
    seen = {sign * b // BINS_PER_ARRAY for b in obs.bins}
    return BIN_ARRAY_RENT_SOL * len(needed - funded), needed <= seen


def crossing_fill(obs: Observation | None, capital: float) -> dict[str, float] | None:
    """Fill inputs for the engine's single paper tasks, or None when unobserved (earns zero)."""
    rate = obs.lp_rate(False) if obs else None
    if rate is None or capital <= 0:
        return None
    depth = obs.depth(obs.active_bin) or 0.0
    return {"volume_sol": depth + capital, "share": capital / (depth + capital),
            "markout_bps": 0.0, "fee_pct": rate * 100}


@dataclass
class PaperCycle:
    """One campaign from open to close. Every leg lands late, at an observed price."""
    cycle_id: str
    strategy_id: str
    ledger: str
    pool: str
    symbol: str
    token_mint: str
    size_sol: float
    params: dict[str, Any]
    opened_at: float
    entry: dict[str, Any] = field(default_factory=dict)
    costs: dict[str, Any] = field(default_factory=dict)  # Frozen at entry, so settings edits cannot rewrite it.
    lag_seed: str = ""  # Cycles sharing a seed land at the same moments, so only their rules differ.

    status: str = "PENDING_OPEN"  # PENDING_OPEN | OPEN | CLOSED | ABANDONED
    side: str = "BID_SOL"
    bins: list[dict[str, float]] = field(default_factory=list)
    pending_leg: dict[str, Any] | None = None
    entry_price: float = 0.0
    last_ts: float = 0.0
    last_price: float = 0.0
    last_rate: float | None = None

    idle_sol: float = 0.0
    idle_tok: float = 0.0
    fee_sol: float = 0.0
    fee_tok: float = 0.0
    initial_sol: float = 0.0
    gross_fee_sol: float = 0.0
    unscored_chatter_sol: float = 0.0
    tx_sol: float = 0.0
    tax_sol: float = 0.0
    exit_slippage_sol: float = 0.0
    route_fee_sol: float = 0.0
    bin_array_rent_sol: float = 0.0
    rent_friction_sol: float = 0.0

    legs: int = 0
    rebalances: int = 0
    down_flips: int = 0
    swaps: int = 0
    placed_offset: int = 1
    oor_since: float | None = None
    peak_pnl_pct: float = 0.0
    trend_ema: float | None = None
    trend_ts: float = 0.0
    share_start: float | None = None
    share_now: float | None = None
    flags: list[str] = field(default_factory=list)
    fills: list[dict[str, Any]] = field(default_factory=list)
    unbooked: dict[str, float] = field(default_factory=dict)
    closed_at: float | None = None
    close_reason: str = ""
    net_sol: float | None = None

    # ---- serialization -------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PaperCycle":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    # ---- helpers -------------------------------------------------------
    def flag(self, name: str) -> None:
        if name not in self.flags:
            self.flags.append(name)

    def schedule(self, action: str, now: float, costs: CostModel, reason: str = "") -> None:
        delay = costs.lag(f"{self.lag_seed or self.cycle_id}:{self.ledger}:{self.legs}")
        self.pending_leg = {"action": action, "land_ts": now + delay, "reason": reason, "asked_at": now}

    def _spend(self, costs: CostModel, signatures: int, priority: float) -> None:
        gas, tip = costs.network_sol * signatures * costs.multiplier, priority * costs.multiplier
        self.tx_sol += gas + tip
        self.unbooked["gas_sol"] = self.unbooked.get("gas_sol", 0.0) + gas
        self.unbooked["priority_sol"] = self.unbooked.get("priority_sol", 0.0) + tip

    def totals(self) -> tuple[float, float]:
        return (self.idle_sol + self.fee_sol + sum(b["sol"] for b in self.bins),
                self.idle_tok + self.fee_tok + sum(b["tok"] for b in self.bins))

    def mark(self, price: float) -> float:
        """Net PnL at mid, the same signal the live engine feeds to TP/SL/TSL."""
        sol, tok = self.totals()
        return sol + tok * price - self.initial_sol - self.tx_sol - self.bin_array_rent_sol

    def _record(self, obs: Observation, *, side: str, tokens: float, price: float, bin_id: int, fee: float = 0.0,
                base_share: float = 1.0, share: float = 1.0, slippage: float = 0.0, tax: float = 0.0,
                refund: float = 0.0, terminal: bool = False) -> None:
        """Append one replay-compatible fill. `replay_tape` rebuilds the PnL from these alone."""
        due, self.unbooked = self.unbooked, {}
        ts = max(obs.ts, self.opened_at)
        self.fills.append(dict(
            kind="swap", synthetic=False, token_mint=self.token_mint, pool=self.pool,
            cycle_id=f"{self.cycle_id}:{self.ledger}", slot=int(ts * 1000), sequence=len(self.fills),
            bin_id=bin_id, ts=ts, decision_ts=self.opened_at, signal_ts=self.opened_at, signal=0.0,
            capital_sol=self.initial_sol, start_mid=self.entry_price, mid=obs.price, markout_ts=ts,
            markout_price=obs.price, bin_price=price, volume_token=tokens / share, side=side,
            bin_supply=1 / share, owned_supply=1.0, base_fee_sol=fee * base_share / share,
            variable_fee_sol=fee * (1 - base_share) / share, gas_sol=due.get("gas_sol", 0.0),
            priority_sol=due.get("priority_sol", 0.0), slippage_sol=slippage, tax_sol=tax,
            rent_paid_sol=due.get("rent_paid_sol", 0.0), rent_refund_sol=refund, terminal=terminal))

    def compact_tape(self) -> None:
        """Fold the tape into one opening fill with the same tokens, cash and costs.

        A position held for days would otherwise grow its saved state without limit. `replay_tape`
        rebuilds the same net PnL from the result. Call it between observations only.
        """
        if self.status != "OPEN" or len(self.fills) < 2:
            return
        cash = tokens = 0.0
        for f in self.fills:
            share = f["owned_supply"] / f["bin_supply"]
            signed = f["volume_token"] * share * (1 if f["side"] == "buy" else -1)
            cash += share * (f["base_fee_sol"] + f["variable_fee_sol"]) - signed * f["bin_price"]
            tokens += signed
        last = self.fills[-1]
        tokens = max(tokens, 1e-12)
        income = cash + tokens * last["bin_price"]
        total = {k: sum(f[k] for f in self.fills)
                 for k in ("gas_sol", "priority_sol", "slippage_sol", "tax_sol", "rent_paid_sol", "rent_refund_sol")}
        total["slippage_sol"] += max(0.0, -income)
        self.fills = [{**last, **total, "side": "buy", "volume_token": tokens, "bin_supply": 1.0, "owned_supply": 1.0,
                       "base_fee_sol": max(0.0, income), "variable_fee_sol": 0.0, "sequence": 0}]

    # ---- lifecycle -----------------------------------------------------
    def step(self, obs: Observation, costs: CostModel) -> str:
        """Advance by one observation. Returns the action taken."""
        if self.status in ("CLOSED", "ABANDONED") or obs.ts <= self.last_ts:
            return "none"
        gap = obs.ts - self.last_ts if self.last_ts else 0.0
        self.last_ts, self.last_price = obs.ts, obs.price
        win = float(self.params.get("ema_window_min") or 0.0)
        if win > 0 and obs.price > 0:
            self.trend_ema = update_trend_ema(self.trend_ema, self.trend_ts, obs.price, obs.ts, win)
            self.trend_ts = obs.ts
        if self.status == "PENDING_OPEN":
            return self._land_open(obs, costs)
        if gap > costs.max_gap_sec:
            self.flag("observation_gap")
        self._accrue(obs, costs, gap)
        rate = obs.lp_rate(costs.base_fee_only)
        self.last_rate = rate if rate is not None else self.last_rate
        pnl_pct = 100 * self.mark(obs.price) / self.initial_sol
        self.peak_pnl_pct = max(self.peak_pnl_pct, pnl_pct)
        self._watch_share(obs)

        if self.pending_leg:
            if obs.ts < self.pending_leg["land_ts"]:
                return "landing"
            leg, self.pending_leg = self.pending_leg, None
            self.legs += 1
            if leg["action"] == "CLOSE":
                return self._land_close(obs, costs, leg["reason"])
            return self._land_rebalance(obs, costs, leg["action"])
        return self._decide(obs, costs, pnl_pct)

    def _decide(self, obs: Observation, costs: CostModel, pnl_pct: float) -> str:
        p = self.params
        sol_only, tsl_trig, tsl_drop = profit_exit_rules(p)
        principal_in_sol = sum(b["tok"] for b in self.bins) * obs.price <= DUST_SOL
        gate_profit = sol_only and not principal_in_sol
        close, reason = evaluate_limits(
            pnl_pct=pnl_pct, peak_pnl_pct=self.peak_pnl_pct,
            take_profit_pct=None if gate_profit else p.get("take_profit_pct"),
            stop_loss_pct=p.get("stop_loss_pct"),
            trailing_stop_trigger_pct=None if gate_profit else tsl_trig,
            trailing_stop_drop_pct=None if gate_profit else tsl_drop)
        held = (obs.ts - self.opened_at) / 3600
        if not close and p.get("max_hold_hours") and held >= p["max_hold_hours"]:
            close, reason = True, f"Max hold reached ({held:.1f}h)"
        drop = p.get("crowding_drop_pct")
        if not close and drop and self.share_start and self.share_now is not None:
            decline = 100 * (1 - self.share_now / self.share_start)
            if decline >= drop:
                close, reason = True, f"crowding_exit (bin share down {decline:.0f}%)"
        if not close and self.down_flips >= p.get("max_consecutive_down_flips", 5):
            close, reason = True, f"Anti-freefall cut ({self.down_flips} consecutive down flips)"
        if not close and is_bear_trend(obs.price, self.trend_ema, p.get("bear_ema_drop_pct")):
            drop_now = 100.0 * (1.0 - obs.price / self.trend_ema)
            close, reason = True, f"Bear trend breakdown (-{drop_now:.1f}% vs {float(p.get('ema_window_min') or 30):g}m EMA)"
        if not close and is_peak_drawdown(pnl_pct, self.peak_pnl_pct, p.get("peak_dd_pct")):
            dd_now = 100.0 * (max(0.0, self.peak_pnl_pct) - pnl_pct) / (100.0 + max(0.0, self.peak_pnl_pct))
            close, reason = True, f"Peak drawdown cut (-{dd_now:.1f}% from +{self.peak_pnl_pct:.1f}% peak)"
        if close:
            self.schedule("CLOSE", obs.ts, costs, reason)
            return "close_requested"
        lower, upper = self.bins[0]["id"], self.bins[-1]["id"]
        flip_bins, bid_recenter, ask_recenter, _ = oor_policy_rules(p)
        move = detect_oor(
            self.side, obs.active_bin, lower, upper, flip_bins, self.placed_offset,
            recenter_bid_bins=bid_recenter, recenter_ask_bins=ask_recenter,
        )
        if move is None:
            self.oor_since = None
            return "hold"
        if self.oor_since is None:
            self.oor_since = obs.ts
        if obs.ts - self.oor_since < p.get("rebalance_delay_sec", 6):
            return "oor_waiting"
        self.oor_since = None
        self.schedule(move, obs.ts, costs)
        return "rebalance_requested"

    def _place(self, obs: Observation, costs: CostModel, side: str, sol: float, tok: float) -> None:
        n = max(1, int(self.params.get("bins", 1)))
        self.placed_offset = off = max(1, int(self.params.get("offset", 1)))
        ids = (range(obs.active_bin - off - n + 1, obs.active_bin - off + 1) if side == "BID_SOL"
               else range(obs.active_bin + off, obs.active_bin + off + n))
        rent, known = bin_array_rent(obs, list(ids))
        if rent:
            self.flag("bin_array_initialized")
            self.bin_array_rent_sol += rent * costs.multiplier
            self.unbooked["rent_paid_sol"] = self.unbooked.get("rent_paid_sol", 0.0) + rent * costs.multiplier
        if not known:
            self.flag("bin_array_unknown")
        self.side = side
        self.bins = [dict(id=i, price=obs.bin_price(i), sol=sol / n, tok=tok / n,
                          pool_f=1.0 if side == "BID_SOL" else 0.0, seen=obs.counters(i)) for i in ids]
        self.share_start = self.share_now = None
        self._watch_share(obs)

    def _land_open(self, obs: Observation, costs: CostModel) -> str:
        leg = self.pending_leg or {"land_ts": obs.ts, "asked_at": obs.ts}
        if obs.ts < leg["land_ts"]:
            return "landing"
        if not obs.verified or not obs.bins:
            if obs.ts - leg["asked_at"] > costs.max_gap_sec:
                self.status = "ABANDONED"
                return "abandoned"
            return "landing"
        self.pending_leg = None
        self.legs += 1
        self.status = "OPEN"
        self.opened_at, self.entry_price, self.initial_sol = obs.ts, obs.price, self.size_sol
        self.entry = {**self.entry, "price_sol": obs.price, "active_bin": obs.active_bin,
                      "fee_mode": obs.fee_mode, "onchain_verified": obs.verified}
        if obs.fee_mode is None:
            self.flag("fee_mode_assumed_input")
        self.last_rate = obs.lp_rate(costs.base_fee_only)
        self.unbooked["rent_paid_sol"] = costs.rent_reserve_sol
        self._spend(costs, 2, costs.meteora_priority_sol)
        self._place(obs, costs, "BID_SOL", self.initial_sol, 0.0)
        return "opened"

    def _accrue(self, obs: Observation, costs: CostModel, gap: float) -> None:
        now_rate = obs.lp_rate(costs.base_fee_only)
        rates = [r for r in (now_rate, self.last_rate) if r is not None]
        # The lower of the two surrounding quotes: crossings themselves lift the variable fee.
        rate = min(rates) if rates and now_rate is not None else None
        for b in self.bins:
            value = b["sol"] + b["tok"] * b["price"]
            if value <= 0:
                continue
            own_f = b["sol"] / value
            depth = obs.depth(b["id"])
            before, b["seen"] = b.get("seen"), obs.counters(b["id"])
            share = 1.0
            if before and b["seen"]:
                share = value / ((depth or 0.0) + value)
                self._earn(obs, b, before, b["seen"], share)
            if obs.active_bin == b["id"]:
                if not depth:
                    continue
                pool_f = obs.bins[b["id"]]["sol"] / depth
                target = min(1.0, max(0.0, own_f + (pool_f - b["pool_f"]) * depth / (depth + value)))
            else:
                target = pool_f = 1.0 if obs.active_bin > b["id"] else 0.0
            b["pool_f"] = pool_f
            moved = (own_f - target) * value
            credited = 0.0
            if abs(moved) > 1e-12:
                side = "buy" if moved > 0 else "sell"
                if rate is None:
                    self.flag("fee_unobserved")
                credited = abs(moved) * (rate or 0.0) * share
                self._convert(obs, b, side, abs(moved), credited, value, depth, costs)
            if obs.active_bin == b["id"] and depth and rate and obs.volume_30m_sol and not b["seen"]:
                seen = obs.volume_30m_sol * min(gap, 1800) / 1800
                self.unscored_chatter_sol += max(0.0, seen * value / (depth + value) * rate - credited)

    def _earn(self, obs: Observation, b: dict[str, Any], before: dict[str, int], after: dict[str, int], share: float) -> None:
        """Our part of the LP fees this bin really paid since the last read."""
        held = min(before["supply"], after["supply"])
        sol, tokens = (share * (max(0, after[k] - before[k]) * held >> 64) / unit
                       for k, unit in (("fee_sol", 1e9), ("fee_tok", after["unit"])))
        self.fee_sol += sol
        self.fee_tok += tokens
        self.gross_fee_sol += sol + tokens * b["price"]
        if sol or tokens:
            self._record(obs, side="buy", tokens=tokens or 1e-12, price=b["price"], bin_id=b["id"],
                         fee=sol + tokens * b["price"], share=share)

    def _convert(self, obs, b, side, moved, fee, value, depth, costs) -> None:
        tokens = moved / b["price"]
        sign = 1 if side == "buy" else -1
        b["tok"] = max(0.0, b["tok"] + sign * tokens)
        b["sol"] = max(0.0, b["sol"] - sign * moved)
        asset = fee_asset(side, obs.fee_mode, obs.sol_is_x)
        fee_tokens = 0.0
        if asset == "tok":
            fee_tokens = fee / b["price"]
            self.fee_tok += fee_tokens
        else:
            self.fee_sol += fee
        self.gross_fee_sol += fee
        net_tokens = sign * tokens + fee_tokens
        base = 1.0
        if obs.effective_fee_pct and obs.base_fee_pct is not None and not costs.base_fee_only:
            base = min(1.0, obs.base_fee_pct / obs.effective_fee_pct)
        self._record(obs, side="buy" if net_tokens >= 0 else "sell", tokens=abs(net_tokens) or 1e-12,
                     price=b["price"], bin_id=b["id"], fee=fee, base_share=base,
                     share=value / ((depth or 0.0) + value))

    def _withhold(self, obs: Observation, tokens: float, transfers: int, costs: CostModel) -> float:
        """Token-2022 transfer tax on each transfer. Returns the tokens that arrive."""
        rate = min(1.0, max(0.0, obs.tax_pct or 0.0) / 100 * costs.multiplier)
        lost = tokens * (1 - (1 - rate) ** transfers)
        if lost > 0:
            value = lost * obs.price
            self.tax_sol += value
            # Replayed as a sale whose whole proceeds are tax: tokens leave and no cash arrives.
            self._record(obs, side="sell", tokens=lost, price=obs.price, bin_id=obs.active_bin, tax=value)
        return tokens - lost

    def _watch_share(self, obs: Observation) -> None:
        target = self.bins[-1 if self.side == "BID_SOL" else 0] if self.bins else None
        depth = obs.depth(target["id"]) if target else None
        if depth is None or not obs.verified:
            return
        own = target["sol"] + target["tok"] * target["price"]
        self.share_now = 100 * own / (depth + own) if own > 0 else None
        if self.share_start is None:
            self.share_start = self.share_now

    def _land_rebalance(self, obs: Observation, costs: CostModel, action: str) -> str:
        to_ask = action in ("TO_ASK", "RECENTER_ASK")
        sol, tok = (sum(b[k] for b in self.bins) for k in ("sol", "tok"))
        sol, tok = sol + self.fee_sol, tok + self.fee_tok
        movable = (tok + self.idle_tok) * obs.price if to_ask else sol + self.idle_sol
        if movable < DUST_SOL:
            # Price came back while the transaction was in flight. The attempt still costs a fee.
            self._spend(costs, 1, costs.meteora_priority_sol)
            self.flag("leg_reverted")
            return "leg_reverted"
        self._spend(costs, 1, costs.meteora_priority_sol)
        self._spend(costs, 2, costs.meteora_priority_sol)
        self.fee_sol = self.fee_tok = 0.0
        self.bins = []
        _, _, _, count_recenter_ask = oor_policy_rules(self.params)
        if to_ask and self.params.get("oor_mode") == "swap":
            self.rebalances += 1
            self.swaps += 1
            self.down_flips += action == "TO_ASK" or (count_recenter_ask and action == "RECENTER_ASK")
            held = self._withhold(obs, tok + self.idle_tok, 2, costs)
            quote = self._sell_cost(held, obs, costs)
            self._record(obs, side="sell", tokens=held, price=obs.price, bin_id=obs.active_bin, slippage=quote["cost"])
            deposit = sol + self.idle_sol + held * obs.price - quote["cost"]
            self.idle_sol = self.idle_tok = 0.0
            self._place(obs, costs, "BID_SOL", deposit, 0.0)
            return "swapped_to_bid"
        arrived = self._withhold(obs, tok, 2 if to_ask else 1, costs)
        self.rebalances += 1
        if to_ask:
            self.down_flips += action == "TO_ASK" or (count_recenter_ask and action == "RECENTER_ASK")
            deposit, self.idle_tok = arrived + self.idle_tok, 0.0
            self.idle_sol += sol
            self._place(obs, costs, "ASK_TOKEN", 0.0, deposit)
            return "rebalanced_to_ask"
        self.down_flips = 0
        deposit, self.idle_sol = sol + self.idle_sol, 0.0
        self.idle_tok += arrived
        self._place(obs, costs, "BID_SOL", deposit, 0.0)
        return "rebalanced_to_bid"

    def _sell_cost(self, tokens: float, obs: Observation, costs: CostModel) -> dict[str, Any]:
        """Charge one token to SOL swap. The caller records the fill and moves the balances."""
        quote = exit_quote(tokens, obs, costs.jupiter_slippage_pct, costs.multiplier)
        self._spend(costs, 1, costs.jupiter_priority_sol)
        if quote["depth"] == "missing":
            self.flag("exit_depth_missing")
        elif quote["depth"] == "exhausted":
            self.flag("exit_beyond_observed_depth")
        self.exit_slippage_sol += quote["cost"]
        self.route_fee_sol += quote["route_fee"]
        return quote

    def _settle(self, obs: Observation, costs: CostModel) -> None:
        sol, tok = self.totals()
        self.bins, self.fee_sol, self.fee_tok = [], 0.0, 0.0
        self.idle_sol, self.idle_tok = sol, tok
        self._spend(costs, 1, costs.meteora_priority_sol)
        cost = 0.0
        if tok * obs.price > DUST_SOL:
            tok = self._withhold(obs, tok, 2, costs)
            self.idle_tok = tok
            cost = self._sell_cost(tok, obs, costs)["cost"]
        hours = max(0.0, obs.ts - self.opened_at) / 3600
        self.rent_friction_sol = min(costs.rent_reserve_sol, costs.multiplier * costs.rent_reserve_sol
                                     * costs.rent_apr_pct / 100 / 8760 * hours)
        sells = tok * obs.price > DUST_SOL
        self._record(obs, side="sell" if sells else "buy", tokens=tok if sells else 1e-12, price=obs.price,
                     bin_id=obs.active_bin, slippage=cost, terminal=True,
                     refund=costs.rent_reserve_sol - self.rent_friction_sol)
        self.idle_sol += tok * obs.price - cost
        self.idle_tok = 0.0
        self.net_sol = (self.idle_sol - self.initial_sol - self.tx_sol
                        - self.bin_array_rent_sol - self.rent_friction_sol)

    def _land_close(self, obs: Observation, costs: CostModel, reason: str) -> str:
        if obs.ts <= self.opened_at:
            self.pending_leg = {"action": "CLOSE", "land_ts": obs.ts, "reason": reason, "asked_at": obs.ts}
            return "landing"
        self._settle(obs, costs)
        self.status, self.closed_at, self.close_reason = "CLOSED", obs.ts, reason
        return "closed"

    def expire(self, now: float, costs: CostModel) -> None:
        """Settle a cycle whose pool stopped answering. It stays visible but never counts as evidence."""
        self.flag("observation_gap")
        self.pending_leg = None
        self._land_close(Observation(now, self.pool, self.token_mint, 0, self.last_price, 1), costs, "Pool data lost")

    def exit_value(self, costs: CostModel, obs: Observation | None = None) -> float | None:
        """Net PnL if this open cycle were closed now. Used so open losers cannot hide."""
        if self.status != "OPEN" or not self.last_price:
            return None
        if obs is None or obs.ts < self.last_ts:
            obs = Observation(self.last_ts, self.pool, self.token_mint, 0, self.last_price, 1,
                              effective_fee_pct=3.0)
        ghost = PaperCycle.from_dict(self.to_dict())
        ghost.fills, ghost.unbooked = [], dict(self.unbooked)
        ghost._settle(obs, costs)
        return ghost.net_sol

    def waterfall(self) -> dict[str, float]:
        """net = fees - markout - gas - slippage - tax - rent. Markout is signed inventory loss."""
        costs = self.tx_sol + self.exit_slippage_sol + self.tax_sol + self.rent_friction_sol + self.bin_array_rent_sol
        net = self.net_sol or 0.0
        return {
            "gross_fee_sol": self.gross_fee_sol,
            "adverse_markout_sol": self.gross_fee_sol - costs - net,
            "priority_and_tx_fee_sol": self.tx_sol,
            "exit_slippage_sol": self.exit_slippage_sol,
            "transfer_tax_sol": self.tax_sol,
            "rent_friction_sol": self.rent_friction_sol,
            "bin_array_rent_sol": self.bin_array_rent_sol,
            "true_net_pnl_sol": net,
        }

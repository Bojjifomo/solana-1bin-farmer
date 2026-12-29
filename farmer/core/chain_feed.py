"""Batched read-only DLMM reader for the Model Study.

One `getMultipleAccounts` call covers every coin, against seven calls per coin through the SDK. It also reads
what the SDK path leaves out: each bin's fee counter. The program adds every swap fee to that counter, so two
reads give the exact LP fee earned in between, trades that went back and forth included.

Account layouts follow the IDL in @meteora-ag/dlmm 1.9.14. An unexpected size, owner or discriminator is
refused. Nothing here signs, sends or knows a key, and errors never include the RPC address.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import time
import urllib.request
from typing import Any, Callable

from .paper_arena import LiveFeed
from .paper_sim import BINS_PER_ARRAY, INPUT_ONLY, ONLY_Y, Observation

PROGRAM = "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo"
ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
PUBLIC_RPC = "https://api.mainnet-beta.solana.com"
PAIR_TAG = hashlib.sha256(b"account:LbPair").digest()[:8]
ARRAY_TAG = hashlib.sha256(b"account:BinArray").digest()[:8]
PAIR_MIN, ARRAY_SIZE, BIN_SIZE, HEADER = 216, 10136, 144, 56
RADIUS = 8


def b58decode(text: str) -> bytes:
    number = 0
    for ch in text:
        number = number * 58 + ALPHABET.index(ch)
    return number.to_bytes(32, "big")


def b58encode(raw: bytes) -> str:
    number, out = int.from_bytes(raw, "big"), ""
    while number:
        number, rest = divmod(number, 58)
        out = ALPHABET[rest] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + out


def _on_curve(raw: bytes) -> bool:
    """Whether 32 bytes decode to an ed25519 point. A program address never does."""
    p = 2**255 - 19
    y = int.from_bytes(raw, "little") & (2**255 - 1)
    if y >= p:
        return False
    d = -121665 * pow(121666, p - 2, p) % p
    x2 = (y * y - 1) * pow(d * y * y + 1, p - 2, p) % p
    return x2 == 0 or pow(x2, (p - 1) // 2, p) == 1


def bin_array_address(pool: str, index: int) -> str:
    seeds = b"bin_array" + b58decode(pool) + index.to_bytes(8, "little", signed=True)
    for bump in range(255, -1, -1):
        found = hashlib.sha256(seeds + bytes([bump]) + b58decode(PROGRAM) + b"ProgramDerivedAddress").digest()
        if not _on_curve(found):
            return b58encode(found)
    raise ValueError("No program address")


def _int(raw: bytes, at: int, size: int, signed: bool = False) -> int:
    return int.from_bytes(raw[at:at + size], "little", signed=signed)


def parse_pair(raw: bytes, now: float) -> dict[str, Any] | None:
    if len(raw) < PAIR_MIN or raw[:8] != PAIR_TAG:
        return None
    step, base = _int(raw, 80, 2), _int(raw, 8, 2) * _int(raw, 80, 2) * 10 * 10 ** raw[34]
    # The variable fee fades between trades, by the same rule the program applies to the next swap.
    quiet, volatility = now - _int(raw, 56, 8, True), _int(raw, 40, 4)
    if quiet >= _int(raw, 10, 2):
        volatility = volatility * _int(raw, 14, 2) // 10_000 if quiet < _int(raw, 12, 2) else 0
    swing = volatility * step
    variable = (_int(raw, 16, 4) * swing * swing + 99_999_999_999) // 100_000_000_000
    return {"active": _int(raw, 76, 4, True), "step": step, "base_fee_pct": base / 1e7,
            "effective_fee_pct": min(100_000_000, base + variable) / 1e7, "protocol_fee_pct": _int(raw, 32, 2) / 100,
            "fee_mode": raw[36] if raw[36] in (INPUT_ONLY, ONLY_Y) else None,
            "mint_x": b58encode(raw[88:120]), "mint_y": b58encode(raw[120:152])}


def parse_bins(raw: bytes, pool: str) -> dict[int, dict[str, int]] | None:
    if len(raw) != ARRAY_SIZE or raw[:8] != ARRAY_TAG or raw[24:56] != b58decode(pool):
        return None
    first, out = _int(raw, 8, 8, True) * BINS_PER_ARRAY, {}
    for i in range(BINS_PER_ARRAY):
        at = HEADER + i * BIN_SIZE
        out[first + i] = {"x": _int(raw, at, 8), "y": _int(raw, at + 8, 8), "supply": _int(raw, at + 32, 16) >> 64,
                          "fx": _int(raw, at + 80, 16), "fy": _int(raw, at + 96, 16)}
    return out


def rpc_accounts(addresses: list[str]) -> list[bytes | None]:
    """Raw account data in order. Raises RuntimeError without ever naming the endpoint."""
    key = os.environ.get("HELIUS_API_KEY", "").strip()
    url = (os.environ.get("SOLANA_RPC_URL", "").strip()
           or (f"https://mainnet.helius-rpc.com/?api-key={key}" if key else PUBLIC_RPC))
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getMultipleAccounts",
                       "params": [addresses, {"encoding": "base64", "commitment": "confirmed"}]}).encode()
    try:
        return _post(url, body, len(addresses))
    except Exception:
        time.sleep(1)  # One quick retry, so a single busy moment at the RPC is not reported as an error.
    try:
        return _post(url, body, len(addresses))
    except Exception as exc:
        raise RuntimeError(f"RPC read failed ({type(exc).__name__})") from None


def _post(url: str, body: bytes, count: int) -> list[bytes | None]:
    request = urllib.request.Request(url, body, {"Content-Type": "application/json", "Accept-Encoding": "gzip",
                                                 "User-Agent": "solana-1bin-farmer"})
    with urllib.request.urlopen(request, timeout=10) as response:
        raw = response.read()
        if response.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    rows = json.loads(raw)["result"]["value"]
    if len(rows) != count:
        raise ValueError
    return [base64.b64decode(r["data"][0]) if r and r["owner"] == PROGRAM else None for r in rows]


class ChainFeed(LiveFeed):
    """`refresh` reads every coin at once, then `observe` hands out what was read."""

    def __init__(self, usage: dict[str, Any] | None = None, get_pool: Callable | None = None,
                 accounts: Callable[[list[str]], list[bytes | None]] = rpc_accounts):
        super().__init__(usage, get_pool=get_pool)
        self._accounts = accounts
        self._active: dict[str, int] = {}
        self._addresses: dict[tuple[str, int], str] = {}
        self._read: dict[str, Observation] = {}

    def _arrays(self, pool: str) -> list[int]:
        """The arrays covering RADIUS bins on both sides of the last known active bin."""
        active = self._active.get(pool)
        if active is None:
            return []
        return sorted({(active + d) // BINS_PER_ARRAY for d in (-RADIUS, 0, RADIUS)})

    def _address(self, pool: str, index: int) -> str:
        if (pool, index) not in self._addresses:
            self._addresses[pool, index] = bin_array_address(pool, index)
        return self._addresses[pool, index]

    def refresh(self, infos: list[dict[str, Any]], *, now: float, cap: int) -> None:
        self._read, todo = {}, list(infos)
        for _ in range(2):  # A pool seen for the first time, or one that jumped, needs a second look.
            if not todo:
                break
            if not self._budget(now, cap, urgent=True):
                self.error = "The daily RPC limit is used up. Paper tests continue tomorrow (UTC)."
                return
            wanted = [(i, None) for i in todo] + [(i, n) for i in todo for n in self._arrays(i["pool"])]
            wanted, started = wanted[:100], time.monotonic()
            self.usage["calls"] += 1
            try:
                raw = self._accounts([i["pool"] if n is None else self._address(i["pool"], n) for i, n in wanted])
            except RuntimeError as exc:
                self.error = f"{exc}. Check SOLANA_RPC_URL or HELIUS_API_KEY."
                return
            at, again = now + time.monotonic() - started, []
            for info in todo:
                mine = {n: data for (i, n), data in zip(wanted, raw) if i is info}
                pair = parse_pair(mine.get(None) or b"", at)
                if not pair:
                    continue
                self._active[info["pool"]] = pair["active"]
                if set(self._arrays(info["pool"])) <= set(mine):
                    obs = self._observation(info, pair, mine, at)
                    if obs:
                        self._read[info["pool"]] = self._last_chain[info["pool"]] = obs
                else:
                    again.append(info)
            todo, now = again, at
        self.error = None if self._read or not infos else "No pool could be read on-chain."

    def _observation(self, info: dict[str, Any], pair: dict[str, Any], mine: dict, now: float) -> Observation | None:
        flip = bool(info["sol_is_x"])
        if pair["step"] != info["bin_step_bps"] or pair["mint_y" if flip else "mint_x"] != info["token_mint"]:
            return None
        try:
            meta = self._pool_meta(info["pool"], now)
        except RuntimeError:
            return None
        decimals = (meta.get("token_y" if flip else "token_x") or {}).get("decimals")
        if not isinstance(decimals, int):
            return None
        unit, active, sign = 10**decimals, pair["active"], -1 if flip else 1
        # Atomic Y per atomic X at bin 0 is 1, so the bin id alone sets the price.
        ratio = (1 + pair["step"] / 10_000) ** active
        price = (1 / ratio if flip else ratio) * unit / 1e9
        volume = (meta.get("volume") or {}).get("30m")
        sol_usd = (meta.get("token_x" if flip else "token_y") or {}).get("price")
        bins = {}
        for index in self._arrays(info["pool"]):
            rows = parse_bins(mine.get(index) or b"", info["pool"])
            for bin_id, b in (rows or {}).items():
                if abs(bin_id - active) > RADIUS:
                    continue
                sol, tokens = (b["x"], b["y"]) if flip else (b["y"], b["x"])
                fee_sol, fee_tok = (b["fx"], b["fy"]) if flip else (b["fy"], b["fx"])
                here = price * (1 + pair["step"] / 10_000) ** (sign * (bin_id - active))
                bins[sign * bin_id] = {"sol": sol / 1e9, "total": sol / 1e9 + tokens / unit * here,
                                       # Counters stay exact integers. Only their difference is turned into SOL.
                                       "supply": b["supply"], "fee_sol": fee_sol, "fee_tok": fee_tok, "unit": unit}
        if sign * active not in bins:
            return None
        return Observation(
            ts=now, pool=info["pool"], token_mint=info["token_mint"], active_bin=sign * active, price=price,
            bin_step_bps=pair["step"], sol_is_x=flip, base_fee_pct=pair["base_fee_pct"],
            effective_fee_pct=pair["effective_fee_pct"], protocol_fee_pct=pair["protocol_fee_pct"],
            fee_mode=pair["fee_mode"], tax_pct=info.get("tax_pct"),
            volume_30m_sol=volume / sol_usd if volume is not None and sol_usd else None, bins=bins, verified=True)

    def observe(self, info: dict[str, Any], **_: Any) -> Observation | None:
        return self._read.get(info["pool"])

"""Batched DLMM reader: addresses, account decoding, one call per round and measured fees (synthetic accounts, offline)."""
from __future__ import annotations

import os
import unittest
from unittest import mock

from farmer.core import chain_feed
from farmer.core.backtester import replay_tape
from farmer.core.chain_feed import ARRAY_TAG, PAIR_TAG, ChainFeed, b58decode, b58encode, bin_array_address, parse_pair
from farmer.core.coin_lab import SOL_MINT
from farmer.core.paper_sim import CostModel, PaperCycle

POOL, MINT, NOW = b58encode(bytes([7]) * 32), b58encode(bytes([9]) * 32), 1_800_000_000


def put(raw, at, size, value, signed=False):
    raw[at:at + size] = int(value).to_bytes(size, "little", signed=signed)


def pair(active, *, step=100, flip=False, volatility=0, updated=NOW):
    raw = bytearray(904)
    raw[:8] = PAIR_TAG
    for at, size, value in ((8, 2, 20_000), (10, 2, 30), (12, 2, 600), (14, 2, 5000), (16, 4, 7500), (32, 2, 1000), (40, 4, volatility)):
        put(raw, at, size, value)
    put(raw, 56, 8, updated)
    put(raw, 76, 4, active, True)
    put(raw, 80, 2, step)
    raw[88:120], raw[120:152] = (b58decode(SOL_MINT), b58decode(MINT)) if flip else (b58decode(MINT), b58decode(SOL_MINT))
    return bytes(raw)


def array(index, bins):
    raw = bytearray(10136)
    raw[:8] = ARRAY_TAG
    put(raw, 8, 8, index, True)
    raw[24:56] = b58decode(POOL)
    for bin_id, (x, y, supply, fx, fy) in bins.items():
        at = 56 + (bin_id - index * 70) * 144
        for off, size, value in ((0, 8, x), (8, 8, y), (32, 16, supply << 64), (80, 16, fx), (96, 16, fy)):
            put(raw, at + off, size, value)
    return bytes(raw)


class ChainCase(unittest.TestCase):
    def setUp(self):
        self.chain, self.calls = {}, []
        self.feed = ChainFeed({}, get_pool=lambda pool: {"token_x": {"decimals": 6}, "token_y": {"price": 60.0}, "volume": {"30m": 600}},
                              accounts=self.accounts)
        self.info = {"pool": POOL, "token_mint": MINT, "bin_step_bps": 100, "sol_is_x": False, "tax_pct": None}

    def accounts(self, addresses):
        self.calls.append(addresses)
        return [self.chain.get(a) for a in addresses]

    def put_bins(self, bins):
        for index in {b // 70 for b in bins}:
            self.chain[bin_array_address(POOL, index)] = array(index, {b: v for b, v in bins.items() if b // 70 == index})

    def read(self, now=NOW):
        self.feed.refresh([self.info], now=now, cap=50_000)
        return self.feed.observe(self.info)


class TestReader(ChainCase):
    def test_addresses_match_the_program(self):
        # Checked against PublicKey.findProgramAddressSync in @solana/web3.js.
        self.assertEqual(bin_array_address("DCQw8rSm4eUkhw4CwfTBz3u8srJ7SYkSDXCLySHrHH5h", -3), "131sguVr1trYEFzF4RjkdZRQeMoJLgmwtZV7E79FMDz9")
        self.assertEqual(bin_array_address("DCQw8rSm4eUkhw4CwfTBz3u8srJ7SYkSDXCLySHrHH5h", 2), "HsMiAtEaiqEV4Y5N4cDy9nfvT6XM7R3ZJRvQPg8cE7Mt")
        self.assertEqual(b58encode(b58decode(SOL_MINT)), SOL_MINT)

    def test_reads_price_depth_and_fee_with_one_call_after_the_first(self):
        self.chain[POOL] = pair(-100)
        self.put_bins({b: (0, 2 * 10**9, 5, 0, 0) if b < -100 else (3 * 10**6, 10**9, 5, 0, 0) for b in range(-110, -90)})
        obs = self.read()
        self.assertEqual((obs.active_bin, obs.verified, obs.effective_fee_pct, obs.protocol_fee_pct), (-100, True, 2.0, 10.0))
        self.assertAlmostEqual(obs.price, 1.01 ** -100 / 1000)
        self.assertAlmostEqual(obs.bins[-101]["total"], 2.0)
        self.assertAlmostEqual(obs.bins[-100]["total"], 1 + 3 * obs.price)
        self.assertEqual(obs.volume_30m_sol, 10)
        self.read()
        self.assertEqual((len(self.calls), self.feed.usage["calls"]), (3, 3))  # Two for the first look, then one.

    def test_sol_as_x_is_flipped(self):
        self.info["sol_is_x"] = True
        self.feed._get_pool = lambda pool: {"token_y": {"decimals": 6}}
        self.chain[POOL] = pair(100, flip=True)
        self.put_bins({b: (10**9, 0, 5, 0, 0) if b > 100 else (0, 10**6, 5, 0, 0) for b in range(90, 111)})
        obs = self.read()
        self.assertEqual(obs.active_bin, -100)
        self.assertAlmostEqual(obs.price, 1000 / 1e9 * 1e6 / 1.01 ** 100 / 1000)
        self.assertEqual((obs.bins[-101]["sol"], obs.bins[-99]["sol"]), (1.0, 0.0))

    def test_variable_fee_fades_like_the_program(self):
        fee = lambda updated: parse_pair(pair(0, volatility=100_000, updated=updated), NOW)["effective_fee_pct"]
        self.assertEqual([fee(NOW), fee(NOW - 60), fee(NOW - 900)], [2.75, 2.1875, 2.0])

    def test_wrong_accounts_and_failures_are_refused(self):
        self.chain[POOL] = pair(0, step=80)
        self.put_bins({b: (1, 1, 1, 0, 0) for b in range(-10, 10)})
        self.assertIsNone(self.read())
        self.chain[POOL] = b"x" * 904
        self.assertIsNone(self.read())
        self.assertIn("No pool", self.feed.error)
        self.feed.usage["calls"] = 50_000
        self.read()
        self.assertIn("limit", self.feed.error)

    def test_errors_never_name_the_endpoint(self):
        with mock.patch.dict(os.environ, SOLANA_RPC_URL="https://secret-host.test/KEY123"), \
                mock.patch.object(chain_feed.time, "sleep"), \
                mock.patch.object(chain_feed.urllib.request, "urlopen", side_effect=OSError("secret-host.test KEY123")):
            with self.assertRaises(RuntimeError) as caught:
                chain_feed.rpc_accounts([POOL])
        self.assertEqual(str(caught.exception), "RPC read failed (OSError)")


class TestMeasuredFees(ChainCase):
    def observe(self, now, active, fees=0, depth=4.5):
        """The bid bin -1 has paid `fees` SOL to its owners so far."""
        self.chain[POOL] = pair(active, updated=now)
        supply = 10**9
        bins = {b: (0, int(depth * 1e9), supply, 0, 0) for b in range(-10, 10)}
        bins[-1] = (0, int(depth * 1e9), supply, 0, int(fees * 1e9 * 2**64 / supply) + 12345)
        self.put_bins(bins)
        return self.read(now)

    def open(self):
        costs = CostModel()
        cycle = PaperCycle("c", "s", "1.0", POOL, "T", MINT, 1.5, {"min_oos_bins": 2}, NOW)
        cycle.schedule("OPEN", NOW, costs)
        self.assertEqual(cycle.step(self.observe(NOW + 13, 0), costs), "opened")
        return cycle, costs

    def test_trades_that_came_back_between_reads_are_paid(self):
        cycle, costs = self.open()
        cycle.step(self.observe(NOW + 23, -1, fees=0.4), costs)
        self.assertAlmostEqual(cycle.gross_fee_sol, 0.4 * 1.5 / 6.0, places=6)  # Shared with the 4.5 SOL already there.
        cycle.step(self.observe(NOW + 33, -1, fees=0.4), costs)
        self.assertAlmostEqual(cycle.gross_fee_sol, 0.1, places=6)  # Nothing traded, nothing earned.
        self.assertEqual(cycle.unscored_chatter_sol, 0.0)

    def test_a_single_crossing_still_pays_our_own_capital_only(self):
        cycle, costs = self.open()
        cycle.step(self.observe(NOW + 23, -3, fees=4.5 * 0.02 * 0.9), costs)
        self.assertAlmostEqual(cycle.gross_fee_sol, 1.5 * 0.02 * 0.9, places=6)
        cycle.compact_tape()
        cycle.schedule("CLOSE", NOW + 23, costs, "end")
        cycle.step(self.observe(NOW + 40, -3, fees=1.0), costs)
        self.assertAlmostEqual(replay_tape(cycle.fills)["cycles"][0]["net_sol"], cycle.net_sol, places=6)


if __name__ == "__main__":
    unittest.main()

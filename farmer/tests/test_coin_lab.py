"""Coin Lab: placements, swap-on-OOR, automatic re-entry and the AUTO variant (fake feed, offline)."""
from __future__ import annotations

import json
import os
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from farmer.core import coin_lab
from farmer.core.backtester import replay_tape
from farmer.core.coin_lab import VARIANTS, CoinLab, router_swap_cost
from farmer.core.journal import JournalStore
from farmer.core.paper_sim import CostModel, PaperCycle, detect_oor
from farmer.core.settings import SettingsStore
from farmer.tests.test_arena_web import WebCase
from farmer.tests.test_paper_arena import FakeFeed, row
from farmer.tests.test_paper_sim import T0, obs, opened, walk

RUG = {"verified": True, "tax_pct": 0.0}


class TestSwapMode(unittest.TestCase):
    def test_offset_places_further_away_and_does_not_recenter_itself(self):
        for offset in (1, 2, 3):
            cycle = opened(offset=offset)
            self.assertEqual([b["id"] for b in cycle.bins], [-offset])
            self.assertEqual(cycle.step(obs(25, 0), CostModel()), "hold")
            self.assertEqual(cycle.step(obs(35, 1), CostModel()), "rebalance_requested")
        self.assertEqual([b["id"] for b in opened(offset=2, bins=3).bins], [-4, -3, -2])
        self.assertIsNone(detect_oor("ASK_TOKEN", -3, 0, 0, 1, 3))

    def test_swap_sells_everything_and_reopens_below_the_new_price(self):
        cycle = opened(oor_mode="swap")
        cycle.step(obs(25, -2), CostModel())
        self.assertEqual(cycle.step(obs(38, -4, swap_cost_pct=1.5), CostModel()), "swapped_to_bid")
        self.assertEqual((cycle.side, cycle.bins[0]["id"], cycle.swaps), ("BID_SOL", -5, 1))
        self.assertEqual(cycle.totals()[1], 0.0)
        self.assertAlmostEqual(cycle.exit_slippage_sol, 0.518 / 1.01**-1 * 1.01**-4 * 0.015, places=6)

    def test_better_than_market_quotes_are_not_credited(self):
        cycle = opened(oor_mode="swap")
        cycle.step(obs(25, -2), CostModel())
        cycle.step(obs(38, -2, swap_cost_pct=-3.0), CostModel())
        self.assertEqual(cycle.exit_slippage_sol, 0.0)

    def test_random_swap_paths_match_the_independent_replay(self):
        for seed in range(20):
            kw = {"tax": (0.0, 3.0)[seed % 2], "swap_cost_pct": (None, 1.2)[seed % 3 > 0]}
            with mock.patch.dict("farmer.tests.test_paper_sim.PARAMS", oor_mode="swap", offset=1 + seed % 3):
                cycle = walk(seed, CostModel(), **kw)
            self.assertGreater(cycle.swaps, 0)
            self.assertAlmostEqual(replay_tape(cycle.fills)["cycles"][0]["net_sol"], cycle.net_sol, delta=1e-8)


class TestCompaction(unittest.TestCase):
    def test_folded_tapes_replay_to_the_same_result(self):
        real = PaperCycle.step

        def folding(cycle, *args):
            action = real(cycle, *args)
            if len(cycle.fills) > 7:
                cycle.compact_tape()
            return action

        for seed in range(30):
            for mode in ("flip", "swap"):
                kw = {"tax": (0.0, 3.0)[seed % 2], "swap_cost_pct": 1.2}
                with mock.patch.dict("farmer.tests.test_paper_sim.PARAMS", oor_mode=mode):
                    plain = walk(seed, CostModel(), **kw)
                    with mock.patch.object(PaperCycle, "step", folding):
                        folded = walk(seed, CostModel(), **kw)
                self.assertLess(len(folded.fills), len(plain.fills))
                self.assertEqual(folded.net_sol, plain.net_sol)
                self.assertAlmostEqual(replay_tape(folded.fills)["cycles"][0]["net_sol"], plain.net_sol, delta=1e-8)


class LabCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("FARMER_OFFLINE", None)
        self.dir, self.now = Path(self.tmp.name), T0
        self.cfg = SettingsStore(self.dir).base_config()
        self.cfg["farmer"]["rebalance_delay_sec"] = 0
        self.cost = 1.0
        self.lab = self.make()

    def make(self):
        feed = FakeFeed()
        feed._pool_meta = lambda pool, now: {"token_x": {"decimals": 6}}
        return CoinLab(self.dir, JournalStore(self.dir), feed, swap_cost=lambda *a: self.cost)

    def start(self, **kw):
        with mock.patch.object(coin_lab.time, "time", return_value=self.now):
            return self.lab.start(row(**kw), 0.5, self.cfg, RUG)

    def tick(self, active=0, dt=13):
        self.now += dt
        self.lab.feed.active["POOL"] = active
        self.lab.tick(self.cfg, now=self.now)


class TestLab(LabCase):
    def test_all_variants_share_one_read_per_tick(self):
        coin = self.start()
        self.tick()
        self.tick()
        self.assertEqual(len(self.lab.feed.seen), 2)
        placed = {k: [b["id"] for b in lane["cycle"].bins] for k, lane in coin["lanes"].items() if lane["cycle"]}
        self.assertEqual(set(placed), set(VARIANTS))  # AUTO waits for evidence.
        self.assertEqual((placed["flip-1"], placed["swap-3"], placed["flip-wide"]), ([-1], [-3], [-3, -2, -1]))

    def test_lab_isolates_variants_and_holds_from_arena_strategy_overrides(self):
        self.cfg["farmer"].update(
            oor_policy="asym_b1_a3", bear_ema_drop_pct=18.0, peak_dd_pct=5.0, profit_exit_mode="sol_tp_adapt120",
        )
        coin = self.start()
        self.tick()
        for key, expected in (("oor_policy", None), ("bear_ema_drop_pct", 100.0),
                              ("peak_dd_pct", 100.0), ("profit_exit_mode", "mtm_tsl5")):
            self.assertEqual(coin["limits"][key], expected)
            for lane_name, lane in (*coin["lanes"].items(), *coin["holds"].items()):
                if lane["cycle"]:
                    self.assertEqual(lane["cycle"].params[key], expected, (lane_name, key))

    def test_a_bid_waits_until_price_has_left_its_bin(self):
        coin = self.start()
        for active in (0, 0, -1, -1, -1):
            self.tick(active)
        for key in ("flip-1", "swap-1"):
            self.assertEqual((coin["lanes"][key]["cycle"].rebalances, coin["lanes"][key]["cycle"].pending_leg), (0, None))
        self.tick(-2)
        self.tick(-2)
        self.assertEqual(coin["lanes"]["swap-1"]["cycle"].swaps, 1)
        self.assertGreater(coin["lanes"]["swap-1"]["cycle"].gross_fee_sol, 0)

    def test_reenters_after_exit_and_cools_down_after_a_loss(self):
        self.cfg["farmer"]["default_limits"]["stop_loss_pct"] = -5
        coin = self.start()
        for active in (0, 0, -20, -20):
            self.tick(active)
        lane = coin["lanes"]["flip-1"]
        self.assertEqual((lane["cycles"], lane["cycle"]), (1, None))
        self.tick(-20)
        self.assertIsNone(lane["cycle"])
        self.tick(-20, dt=601)
        self.assertIsNotNone(lane["cycle"])

    def test_auto_waits_then_follows_past_winners_only(self):
        coin = self.start()
        rng, active = random.Random(1), 0
        for i in range(400):
            active += rng.choice((-1, 0, 1))
            before = coin["leader"]
            self.tick(active)
            if self.now - T0 < coin_lab.WARMUP_SEC:
                self.assertIsNone(coin["lanes"]["auto"]["cycle"])
                self.assertIsNone(before)
        self.assertIn(coin["leader"], VARIANTS)
        self.assertGreater(coin["lanes"]["auto"]["cycles"] + bool(coin["lanes"]["auto"]["cycle"]), 0)
        view = self.lab.view(self.now)["coins"][0]
        self.assertEqual(len(view["lanes"]), 9)
        rows = [r for r in self.lab.journal._read(self.lab.journal.paper_path) if r["kind"] == "lab"]
        self.assertTrue(rows)
        self.assertFalse([r for r in rows if "replay_mismatch" in r["flags"]])
        self.assertEqual(self.lab.journal.arena_cycles() + self.lab.journal.list_entries(), [])

    def test_auto_stays_in_sol_when_everything_loses(self):
        self.cost = 9.0
        self.cfg["farmer"]["max_consecutive_down_flips"] = 50
        coin = self.start()
        for i in range(200):
            self.tick(-i // 2)
        self.assertIsNone(coin["leader"])
        self.assertIsNone(coin["lanes"]["auto"]["cycle"])
        self.assertEqual(coin["lanes"]["auto"]["closed_net"], 0.0)

    def test_restart_stop_and_remove(self):
        coin = self.start()
        for active in (0, 0, -2):
            self.tick(active)
        before = {k: v["cycle"].to_dict() for k, v in coin["lanes"].items() if v["cycle"]}
        self.lab = self.make()
        coin = self.lab.coins[0]
        self.assertEqual({k: v["cycle"].to_dict() for k, v in coin["lanes"].items() if v["cycle"]}, before)
        with self.assertRaisesRegex(ValueError, "Stop"):
            self.lab.remove(coin["id"])
        self.lab.stop(coin["id"])
        self.tick(-2)
        self.assertFalse([k for k, v in coin["lanes"].items() if v["cycle"]])
        self.tick(-2, dt=5000)
        self.assertFalse([k for k, v in coin["lanes"].items() if v["cycle"]])
        self.lab.remove(coin["id"])
        self.assertEqual(self.lab.view()["coins"], [])

    def test_hold_lanes_match_until_the_first_time_exit(self):
        self.cfg["farmer"]["default_limits"].update(take_profit_pct=0.01, stop_loss_pct=-90)
        self.enterContext(mock.patch.object(self.lab, "_save"))  # Saving is covered elsewhere and slow here.
        self.enterContext(mock.patch.object(coin_lab, "COMPACT_AT", 10))
        coin = self.start()
        path, ticks = (0, 0, 0, -1, -2, -2, -2, -1, 0, 1), 0

        def run(hours, dt=120):
            nonlocal ticks
            for _ in range(int(hours * 3600 / dt)):
                ticks += 1
                self.tick(path[ticks // 12 % len(path)], dt)

        run(3.9)
        first, second, third = (coin["holds"][k] for k in ("hold-4", "hold-24", "hold-none"))
        same = lambda lane: {**lane["cycle"].to_dict(), "cycle_id": "", "strategy_id": "", "params": {},
                             "fills": len(lane["cycle"].fills)}
        self.assertGreaterEqual(first["cycle"].rebalances, 2)
        self.assertEqual(same(first), same(second))
        self.assertEqual(same(first), same(third))
        self.assertEqual([first["cycles"], coin["lanes"]["flip-1"]["cycles"] > 0], [0, True])  # TP is off here only.
        run(0.5)
        self.assertEqual([x["cycles"] for x in (first, second, third)], [1, 0, 0])
        self.assertIn("Max hold", first["last_exit"])
        run(21)
        self.assertEqual([second["cycles"], third["cycles"]], [1, 0])
        run(30)
        self.assertEqual(third["cycles"], 0)
        self.assertLessEqual(len(third["cycle"].fills), coin_lab.COMPACT_AT + 5)
        view = self.lab.view(self.now)["coins"][0]
        self.assertGreater(view["holds"][2]["held_h"], 50)
        self.assertAlmostEqual(view["holds"][0]["longest_h"], 4.0, delta=0.2)
        self.lab.stop(coin["id"])
        self.tick(0, 60)
        self.tick(0, 60)
        self.assertEqual(third["cycles"], 1)
        rows = [r for r in self.lab.journal._read(self.lab.journal.paper_path) if r.get("variant") == "hold-none"]
        self.assertEqual([("replay_mismatch" in r["flags"], r["close_reason"]) for r in rows], [(False, "Lab stopped")])

    def test_a_coin_saved_before_the_hold_test_gains_it(self):
        self.start()
        self.tick()
        saved = json.loads(self.lab.path.read_text())
        for key in ("holds", "hold_since"):
            del saved["coins"][0][key]
        self.lab.path.write_text(json.dumps(saved))
        self.lab = self.make()
        self.assertIsNone(self.lab.error)
        self.assertEqual(set(self.lab.coins[0]["holds"]), set(coin_lab.HOLDS))
        self.tick()
        self.assertTrue(all(x["cycle"] for x in self.lab.coins[0]["holds"].values()))
        saved["coins"][0]["running"] = False
        self.lab.path.write_text(json.dumps(saved))
        self.assertEqual(self.make().view()["coins"][0]["holds"], [])

    def test_limits_and_warnings(self):
        for size in (0, -1, float("nan"), 1000):
            with self.assertRaises(ValueError):
                self.lab.start(row(), size, self.cfg, RUG)
        coin = self.lab.start(row(hard_bans=[{"label": "RATIO", "reason": "thin"}]), 0.5, self.cfg, {"tax_pct": None})
        self.assertEqual(len(coin["warnings"]), 2)
        with self.assertRaises(ValueError):
            self.lab.start(row(), 0.5, self.cfg, RUG)
        for i in range(2):
            self.lab.start(row(f"P{i}", f"M{i}"), 0.5, self.cfg, RUG)
        with self.assertRaisesRegex(ValueError, "3 coins"):
            self.lab.start(row("P9", "M9"), 0.5, self.cfg, RUG)

    def test_corrupt_state_and_offline_do_nothing(self):
        self.start()
        with mock.patch.dict(os.environ, FARMER_OFFLINE="1"):
            self.tick()
        self.assertEqual(self.lab.feed.seen, [])
        self.lab.path.write_text("{")
        self.lab = self.make()
        self.tick()
        self.assertEqual(self.lab.path.read_text(), "{")
        self.assertIn("unreadable", self.lab.view()["error"])

    def test_quote_failure_falls_back_to_the_pool_fee(self):
        coin = self.start()
        self.lab._swap_cost = mock.Mock(side_effect=RuntimeError("down"))
        self.assertIsNone(self.lab._quote(coin, obs(1, 0), True))

    def test_router_quote_is_checked(self):
        good = {"inputMint": "M", "outputMint": coin_lab.SOL_MINT, "inAmount": "500000000", "outAmount": "490000000"}
        with mock.patch.object(coin_lab.api, "http_json", return_value=good) as call:
            self.assertAlmostEqual(router_swap_cost("M", 500, 6, 0.001), 2.0)
            self.assertIn("lite-api.jup.ag/swap/v1/quote", call.call_args[0][0])
            for bad in ({"inputMint": "X"}, {"inAmount": "1"}, {"outAmount": "0"}, {"outAmount": None}):
                call.return_value = {**good, **bad}
                self.assertIsNone(router_swap_cost("M", 500, 6, 0.001), bad)


class TestLabApi(WebCase):
    def test_lab_is_live_data_only_and_stays_out_of_tasks(self):
        pool = self.runtime.screener.last_rows[0]["pool"]
        code, data = self.req("/api/lab/start", {"pool": pool})
        self.assertEqual(code, 400)
        self.assertIn("live scan", data["error"])
        self.runtime.screener.source = "live-meteora"
        self.runtime.screener.last_rows[0].update(sample=False, tax_verified=True, tax_pct=0.0)
        with mock.patch.dict(os.environ, FARMER_OFFLINE="0"):
            code, data = self.req("/api/lab/start", {"pool": pool, "size_sol": 0.5})
        self.assertEqual(code, 201)
        self.assertEqual(self.req("/api/tasks")[1]["tasks"], [])
        self.assertEqual(self.req("/api/lab")[1]["coins"][0]["id"], data["id"])
        self.assertEqual(self.req("/api/lab/remove", {"id": data["id"]})[0], 400)
        self.assertEqual(self.req("/api/lab/stop", {"id": data["id"]})[0], 200)
        self.assertEqual(self.req("/api/lab/remove", {"id": data["id"]})[1]["coins"], [])

    def test_a_lab_failure_does_not_stop_the_arena(self):
        with mock.patch.object(self.runtime.lab, "tick", side_effect=RuntimeError("x")), \
                mock.patch.object(self.runtime, "arena_tick") as arena:
            self.runtime.paper_tick()
        arena.assert_called_once()


if __name__ == "__main__":
    unittest.main()

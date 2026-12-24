"""Model Study: fixed model, balanced coin picks, 4-hour comparison and pattern verdicts (fake feed, offline)."""
from __future__ import annotations

import os
import random
from unittest import mock

from farmer.core import model_study
from farmer.core.journal import JournalStore
from farmer.core.model_study import MODEL, ModelStudy, eligible, evaluate, features, rank_p
from farmer.tests.test_arena_web import WebCase
from farmer.tests.test_coin_lab import RUG, LabCase
from farmer.tests.test_paper_arena import FakeFeed, row
from farmer.tests.test_paper_sim import T0

HOUR = 3600


def bars(now, swing=0.01, drift=0.0):
    out, price = [], 1.0
    for i in range(13):
        price *= 1 + drift / 13
        out.append({"timestamp": now - 3900 + i * 300, "open": price, "high": price * (1 + swing), "low": price, "close": price})
    return out


def result(i, net, **f):
    return {"symbol": f"T{i}", "token_mint": f"M{i}", "pool": f"P{i}", "started_at": T0 + i, "hours": 4.0, "net_4h_pct": net,
            "net_pct": net, "fees_pct": 1.0, "costs_pct": 0.1, "cycles": 1, "rebalances": 5, "gaps": 0, "last_exit": "x",
            "tax_verified": True, "features": {"swing_5m_pct": 2.0, "move_1h_pct": 1.0, "age_h": 50.0, "mcap_usd": 1e6,
                                               "tvl_usd": 3e4, "vol_tvl_1h_pct": 30.0, "fee_ratio": 2.0, **f}}


class StudyCase(LabCase):
    def make(self):
        feed = FakeFeed()
        feed._pool_meta = lambda pool, now: {"token_x": {"decimals": 6}, "created_at": (T0 - 48 * HOUR) * 1000}
        self.wild = set()
        return ModelStudy(self.dir, JournalStore(self.dir), feed, swap_cost=lambda *a: 1.0, rng=random.Random(5),
                          candles=lambda pool: bars(self.now, 0.2 if pool in self.wild else 0.01), rugcheck=lambda mint: self.rug)

    def setUp(self):
        self.rug = RUG
        super().setUp()
        self.study = self.lab
        self.rows = [row(f"P{i}", f"M{i}", bin_step_bps=100, base_fee_pct=2.0, vol_1h_usd=5000, mcap_usd=8e5, sample=False)
                     for i in range(8)]
        self.wild.update(f"P{i}" for i in range(4))

    def go(self, active=0, dt=30):
        self.now += dt
        self.study.feed.active = dict.fromkeys((f"P{i}" for i in range(9)), active)
        with mock.patch("farmer.core.coin_lab.time.time", return_value=self.now):
            self.study.tick(self.cfg, now=self.now, rows=self.rows)


class TestStudy(StudyCase):
    def test_picks_calm_and_other_coins_in_turn_with_the_fixed_model(self):
        self.cfg["farmer"]["max_hold_hours"] = 1.0
        self.go()
        self.assertEqual(self.study.coins, [])  # Off until started.
        self.study.set_enabled(True)
        for _ in range(12):
            self.go()
        self.assertEqual([c["info"]["pool"] in self.wild for c in self.study.coins], [False, True, False])
        cycle = self.study.coins[0]["lanes"]["model"]["cycle"]
        self.assertEqual((cycle.size_sol, [b["id"] for b in cycle.bins]), (1.5, [-1]))
        self.assertEqual({k: cycle.params[k] for k in MODEL}, MODEL)
        self.assertEqual(self.study.view(self.now)["running"][1]["calm"], False)

    def test_four_hour_mark_then_replaces_losers_and_extends_winners(self):
        self.study.set_enabled(True)
        self.enterContext(mock.patch.object(self.study, "_save"))
        with mock.patch.object(model_study, "PICK_EVERY_SEC", 10**9):
            self.study._picked_at = -10**9
            self.go()
            coin = self.study.coins[0]
            path = (0, 0, -1, -2, -2, -1, 0, 1)
            for i in range(int(4.2 * 60)):
                self.go(path[i // 10 % 8], 60)
            self.assertGreater(coin["net_4h_pct"], 0)
            self.assertTrue(coin["running"])
            for i in range(20 * 30):
                self.go(path[i // 5 % 8], 120)
        self.assertEqual(self.study.coins, [])
        done = self.study.results[0]
        self.assertEqual(done["net_4h_pct"], coin["net_4h_pct"])
        self.assertAlmostEqual(done["hours"], 24, delta=0.2)
        self.assertEqual(done["features"]["age_h"], round(48 + 30 / HOUR, 2))
        self.study._picked_at = 0
        self.study.tested = {f"M{i}": self.now for i in range(8) if f"M{i}" != done["token_mint"]}
        self.go()  # Tested again only after a day.
        coin = self.study.coins[0]
        self.assertEqual(coin["info"]["token_mint"], done["token_mint"])
        for i in range(int(4.2 * 60)):
            self.go(-i // 4, 60)
        self.assertEqual(len(self.study.results), 2)
        self.assertLess(self.study.results[1]["net_4h_pct"], 0)
        self.assertEqual(self.study.view(self.now)["evaluation"]["coins"], 1)

    def test_restart_keeps_the_trial_and_a_long_outage_throws_it_away(self):
        self.study.set_enabled(True)
        for _ in range(3):
            self.go()
        first = self.study.coins[0]["id"]
        self.study = self.lab = self.make()
        self.go()
        self.assertEqual((self.study.enabled, self.study.coins[0]["id"]), (True, first))
        self.go(dt=2 * HOUR)
        self.go()
        self.assertNotIn(first, [c["id"] for c in self.study.coins])
        self.assertEqual((self.study.results, self.study.discarded > 0), ([], True))

    def test_stop_closes_and_keeps_no_partial_result(self):
        self.study.set_enabled(True)
        for _ in range(3):
            self.go()
        self.study.set_enabled(False)
        self.go()
        self.go()
        self.assertEqual((self.study.coins, self.study.results, self.study.discarded), ([], [], 2))

    def test_unreadable_pools_are_dropped_and_taxed_tokens_skipped(self):
        self.study.set_enabled(True)
        self.rug = {"verified": False, "tax_pct": None, "risks": ["Transfer fee enabled"]}
        self.go()
        self.assertEqual(self.study.coins, [])
        self.assertIn("pajak transfer", self.study.note)
        self.rug = {"verified": False, "tax_pct": None}
        self.go(dt=61)
        self.assertEqual(len(self.study.coins), 1)
        for _ in range(20):
            self.go(None, 60)
        self.assertEqual((self.study.discarded > 0, self.study.results), (True, []))

    def test_eligible_and_features(self):
        self.assertTrue(eligible(self.rows[0]))
        for bad in ({"bin_step_bps": 20}, {"base_fee_pct": 0.2}, {"vol_1h_usd": 0}, {"mcap_usd": None}, {"sample": True}):
            self.assertFalse(eligible({**self.rows[0], **bad}), bad)
        f = features(self.rows[0], bars(T0, 0.05, 0.10), None, T0)
        self.assertAlmostEqual(f["swing_5m_pct"], 5.0, delta=1.0)
        self.assertAlmostEqual(f["move_1h_pct"], 10.0, delta=1.0)
        self.assertIsNone(f["age_h"])
        self.assertIsNone(features(self.rows[0], bars(T0)[:4], None, T0))
        self.assertIsNone(features(self.rows[0], bars(T0 - 7200), None, T0))


class TestEvaluate(StudyCase):
    def test_verdicts_need_enough_coins_and_a_real_gap(self):
        rng = random.Random(3)
        noise = [result(i, rng.gauss(0, 3), swing_5m_pct=2 if i % 2 else 12) for i in range(60)]
        self.assertEqual({p["verdict"] for p in evaluate(noise)["patterns"]} - {"too few coins"}, {"no difference"})
        real = [result(i, rng.gauss(3 if i % 2 else -3, 3), swing_5m_pct=2 if i % 2 else 12) for i in range(60)]
        calm = evaluate(real)["patterns"][0]
        self.assertEqual((calm["verdict"], calm["high"]["label"], calm["high"]["n"]), ("clear", "calm", 30))
        self.assertEqual(evaluate(real[:12])["patterns"][0]["verdict"], "too few coins")

    def test_one_lucky_coin_does_not_make_a_pattern(self):
        rows = [result(i, 500.0 if i == 1 else -1.0 + i / 100, swing_5m_pct=2 if i % 2 else 12) for i in range(40)]
        ev = evaluate(rows)
        self.assertEqual(ev["patterns"][0]["verdict"], "no difference")
        self.assertGreater(ev["overall"]["mean_pct"], 0)
        self.assertLess(ev["mean_without_best3_pct"], 0)

    def test_rank_p_and_empty_study(self):
        self.assertEqual(rank_p([1.0] * 10, [1.0] * 10), 1.0)
        self.assertAlmostEqual(rank_p(list(range(10)), list(range(10, 20))), 0.00018, delta=0.00002)
        self.assertEqual(evaluate([])["coins"], 0)
        self.assertIn("none yet", self.study.report())
        self.study.results = [result(0, 5.0), result(1, -5.0)]
        self.assertIn("T0 4h +5.00%", self.study.report())
        self.assertEqual(self.study.view()["tape"], [{"symbol": "T0", "net_4h_pct": 5.0}, {"symbol": "T1", "net_4h_pct": -5.0}])


class TestStudyApi(WebCase):
    def test_endpoints_refuse_offline_and_never_touch_tasks(self):
        self.assertFalse(self.req("/api/study")[1]["enabled"])
        self.assertEqual(self.req("/api/study", {"enabled": True})[0], 400)
        self.assertEqual(self.req("/api/study", {"enabled": "yes"})[0], 400)
        with mock.patch.dict(os.environ, FARMER_OFFLINE="0"):
            self.assertTrue(self.req("/api/study", {"enabled": True})[1]["enabled"])
        self.assertFalse(self.req("/api/study", {"enabled": False})[1]["enabled"])
        self.assertIn("Model Study report", self.req("/api/study/report")[1]["report"])
        self.assertEqual(self.req("/api/tasks")[1]["tasks"], [])

    def test_a_study_failure_does_not_stop_the_arena(self):
        with mock.patch.object(self.runtime.study, "tick", side_effect=RuntimeError("x")), \
                mock.patch.object(self.runtime, "arena_tick") as arena:
            self.runtime.paper_tick()
        arena.assert_called_once()


del LabCase, StudyCase, WebCase  # Imported or shared bases hold no tests of their own.

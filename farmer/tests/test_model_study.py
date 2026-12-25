"""Model Study: parallel methods, balanced picks, fair marks, and rules that new coins must confirm (fake feed, offline)."""
from __future__ import annotations

import json
import os
import random
from unittest import mock

from farmer.core import model_study
from farmer.core.journal import JournalStore
from farmer.core.model_study import (METHODS, MODEL, SERIES, ModelStudy, eligible, evaluate, features, find_rule, paired_p,
                                      trend)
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


def result(i, net, methods=None, **f):
    nets = {**dict.fromkeys(METHODS, net), **(methods or {})}
    return {"symbol": f"T{i}", "token_mint": f"M{i}", "pool": f"P{i}", "started_at": T0 + i, "tax_verified": True,
            "price_4h_pct": net, "low_4h_pct": min(net, 0) - 1,
            "methods": {k: {"marks": {"1": v / 4, "2": v / 2, "4": v, "8": v}, "fees_pct": 1.0, "costs_pct": 0.1, "moves": 5,
                            "gaps": 0, "last_exit": "x"} for k, v in nets.items()},
            "features": {"swing_5m_pct": 2.0, "move_1h_pct": 1.0, "trend_1h_pct": 1.0, "trend_15m_pct": 0.5, "off_high_pct": 1.0,
                         "age_h": 50.0, "mcap_usd": 1e6, "tvl_usd": 3e4, "vol_tvl_1h_pct": 30.0, "fee_ratio": 2.0,
                         "share_pct": 20.0, "wall_ratio": 2.0, **f}}


class StudyCase(LabCase):
    def make(self):
        feed = FakeFeed()
        feed.refresh = lambda infos, now, cap: self.batches.append(len(infos))
        feed._pool_meta = lambda pool, now: {"token_x": {"decimals": 6}, "created_at": (T0 - 48 * HOUR) * 1000}
        self.wild = set()
        return ModelStudy(self.dir, JournalStore(self.dir), feed, swap_cost=lambda *a: 1.0, rng=random.Random(5),
                          candles=lambda pool: bars(self.now, 0.2 if pool in self.wild else 0.01), rugcheck=lambda mint: self.rug)

    def setUp(self):
        self.rug, self.batches = RUG, []
        super().setUp()
        self.study = self.lab
        self.rows = [row(f"P{i}", f"M{i}", bin_step_bps=100, base_fee_pct=2.0, vol_1h_usd=5000, mcap_usd=8e5, sample=False)
                     for i in range(14)]
        self.wild.update(f"P{i}" for i in range(4))

    def go(self, active=0, dt=30):
        self.now += dt
        self.study.feed.active = dict.fromkeys((f"P{i}" for i in range(14)), active)
        with mock.patch("farmer.core.coin_lab.time.time", return_value=self.now):
            self.study.tick(self.cfg, now=self.now, rows=self.rows)


class TestStudy(StudyCase):
    def test_picks_calm_and_other_coins_in_turn_with_the_fixed_model(self):
        self.cfg["farmer"]["max_hold_hours"] = 1.0
        self.go()
        self.assertEqual(self.study.coins, [])  # Off until started.
        self.study.set_enabled(True)
        for _ in range(24):
            self.go()
        self.assertEqual(len(self.study.coins), 10)
        self.assertEqual([c["info"]["pool"] in self.wild for c in self.study.coins[:6]], [False, True] * 3)
        self.assertEqual(set(self.study.coins[0]["lanes"]), set(METHODS))
        cycle = self.study.coins[0]["lanes"]["base"]["cycle"]
        self.assertEqual((cycle.size_sol, [b["id"] for b in cycle.bins]), (1.5, [-1]))
        self.assertEqual({k: cycle.params[k] for k in MODEL}, MODEL)
        self.assertEqual([b["id"] for b in self.study.coins[0]["lanes"]["far"]["cycle"].bins], [-2])
        self.assertEqual(len(self.study.coins[0]["lanes"]["wide"]["cycle"].bins), 3)
        self.assertEqual(self.study.view(self.now)["running"][1]["calm"], False)
        self.assertLessEqual(len(self.batches), 24)  # One batched read per tick, however many coins run.

    def test_every_coin_runs_eight_hours_and_counts_from_the_fourth(self):
        self.study.set_enabled(True)
        self.enterContext(mock.patch.object(self.study, "_save"))
        with mock.patch.object(model_study, "PICK_EVERY_SEC", 10**9):
            self.study._picked_at = -10**9
            self.go()
            coin = self.study.coins[0]
            path = (0, 0, -1, -2, -2, -1, 0, 1)
            for i in range(250):
                self.go(path[i // 10 % 8], 60)
            view = self.study.view(self.now)  # Still running, so a winner is counted as early as a loser.
            self.assertEqual((view["evaluation"]["coins"], len(view["running"]), self.study.results), (1, 1, []))
            net = view["running"][0]["net_4h_pct"]
            self.assertEqual(view["evaluation"]["tape"], [{"symbol": coin["info"]["symbol"], "net_4h_pct": net}])
            for i in range(240):
                self.go(-3 - i // 10, 60)
        self.assertEqual(self.study.coins, [])
        done = self.study.results[0]
        self.assertEqual(done["methods"]["base"]["marks"]["4"], net)
        self.assertEqual(set(done["methods"]["base"]["marks"]), {"1", "2", "4", "8"})
        self.assertLess(done["methods"]["base"]["marks"]["8"], net)
        self.assertEqual(done["features"]["age_h"], round(48 + 30 / HOUR, 2))
        self.assertGreater(done["features"]["share_pct"], 0)

    def test_once_never_reenters_and_base_does(self):
        self.study.set_enabled(True)
        self.enterContext(mock.patch.object(self.study, "_save"))
        with mock.patch.object(model_study, "PICK_EVERY_SEC", 10**9):
            self.study._picked_at = -10**9
            for i in range(200):
                self.go(-i // 3, 60)
        lanes = self.study.coins[0]["lanes"]
        self.assertGreater(lanes["base"]["cycles"], 1)
        for key in ("once", "tight"):
            self.assertEqual((lanes[key]["cycles"], lanes[key]["cycle"]), (1, None), key)
        self.assertGreater(lanes["tight"]["closed_net"], lanes["once"]["closed_net"])
        self.assertGreater(lanes["once"]["closed_net"], lanes["base"]["closed_net"])

    def test_results_from_the_first_series_are_kept_apart(self):
        old = {"schema": 1, "coins": [{"id": "x"}], "enabled": True, "results": [{"symbol": "OLD"}], "tested": {"M0": T0},
               "discarded": 3, "picks": 9}
        (self.dir / "model_study.json").write_text(json.dumps(old))
        study = self.make()
        self.assertEqual((study.error, study.enabled, study.coins, study.results, study.tested), (None, True, [], [], {}))
        study.set_enabled(True)
        saved = json.loads((self.dir / "model_study.json").read_text())
        self.assertEqual((saved["series"], saved["archive"]), (SERIES, [{"symbol": "OLD"}]))
        self.assertEqual(self.make().view()["archived"], 1)

    def test_restart_keeps_the_trial_and_a_long_outage_throws_it_away(self):
        self.study.set_enabled(True)
        for _ in range(3):
            self.go()
        first = self.study.coins[0]["id"]
        self.go(dt=61)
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
        self.assertAlmostEqual(f["trend_1h_pct"], 10.0, delta=1.0)
        self.assertIsNone(f["age_h"])
        self.assertLess(features({**self.rows[0], "sol_is_x": True}, bars(T0, 0.05, 0.10), None, T0)["trend_1h_pct"], -8)
        self.assertIsNone(features(self.rows[0], bars(T0)[:4], None, T0))
        self.assertIsNone(features(self.rows[0], bars(T0 - 7200), None, T0))


class TestEvaluate(StudyCase):
    def test_traits_need_enough_coins_and_a_real_trend(self):
        rng = random.Random(3)
        real = []
        for i in range(60):
            swing = rng.uniform(0, 10)
            real.append(result(i, rng.gauss(5 - swing, 2), swing_5m_pct=swing, age_h=rng.uniform(1, 99)))
        found = {p["key"]: p for p in evaluate(real)["patterns"]}
        self.assertEqual((found["swing_5m_pct"]["verdict"], found["age_h"]["verdict"]), ("clear", "no difference"))
        low, _, high = found["swing_5m_pct"]["thirds"]
        self.assertGreater(low["median_pct"], high["median_pct"])
        self.assertEqual({p["verdict"] for p in evaluate(real[:19])["patterns"]}, {"too few coins"})
        lucky = [result(i, 500.0 if i == 1 else -1.0 + i % 7 / 100, swing_5m_pct=2 if i % 2 else 12) for i in range(40)]
        ev = evaluate(lucky)
        self.assertNotEqual(next(p for p in ev["patterns"] if p["key"] == "swing_5m_pct")["verdict"], "clear")
        self.assertGreater(ev["overall"]["mean_pct"], 0)
        self.assertLess(ev["mean_without_best3_pct"], 0)

    def test_methods_are_compared_on_the_same_coins(self):
        rng = random.Random(4)
        rows = [result(i, net := rng.gauss(0, 10), {"once": net + 1 + rng.random(), "far": net + rng.gauss(0, 1)}) for i in range(30)]
        methods = {m["key"]: m for m in evaluate(rows)["methods"]}
        # One percent is lost in ten percent of noise between coins, but not between two methods on one coin.
        self.assertEqual((methods["once"]["verdict"], methods["far"]["verdict"], methods["base"]["verdict"]),
                         ("clear", "no difference", "base"))
        self.assertAlmostEqual(methods["base"]["hours"][0]["mean_pct"], methods["base"]["mean_pct"] / 4, places=2)

    def test_a_rule_from_noise_is_rarely_confirmed(self):
        confirmed = suggested = 0
        for seed in range(25):
            rng = random.Random(seed)
            rows = [result(i, 0, {k: rng.gauss(-1, 5) for k in METHODS}, **{k: rng.random() for k in ("age_h", "swing_5m_pct", "tvl_usd")})
                    for i in range(140)]
            rule = find_rule(rows)
            suggested += rule["status"] != "none"
            confirmed += rule["status"] == "confirmed"
        self.assertGreater(suggested, 15)  # The search alone is fooled most of the time.
        self.assertLessEqual(confirmed, 1)

    def test_a_real_rule_is_found_fixed_and_confirmed(self):
        def rows(n):
            rng = random.Random(7)
            out = []
            for i in range(n):
                age, noise = rng.uniform(0, 100), rng.gauss(0, 2)
                out.append(result(i, -4 + noise, {"take": noise + (4 if age >= 50 else -4)}, age_h=age))
            return out
        self.assertIsNone(find_rule(rows(39)))
        first = find_rule(rows(45))
        self.assertEqual((first["method"], first["feature"], first["side"], first["status"]), ("take", "age_h", "high", "testing"))
        later = find_rule(rows(140))
        self.assertEqual((later["limit"], later["status"]), (first["limit"], "confirmed"))
        self.assertEqual(find_rule([result(i, -3 + i / 1000) for i in range(60)])["status"], "none")

    def test_statistics_empty_study_and_report(self):
        self.assertEqual(trend([1.0] * 10, list(range(10))), (0.0, 1.0))
        self.assertAlmostEqual(trend(list(range(10)), list(range(10)))[0], 1.0)
        self.assertEqual(paired_p([1.0] * 9), 1.0)
        self.assertLess(paired_p([1.0 + i for i in range(20)]), 0.001)
        self.assertEqual((evaluate([])["coins"], evaluate([])["why"]), (0, None))
        self.assertIn("none yet", self.study.report())
        self.study.results = [result(0, 5.0), result(1, -5.0), result(0, 99.0) | {"started_at": T0 + 99}]
        text = self.study.report()
        for expected in ("T0 4h base +5.00", "Needs 40 coins", "once (Stop after the first exit)", "Lost 1, of which 1 fell"):
            self.assertIn(expected, text)
        self.assertEqual(self.study.view()["evaluation"]["tape"],
                         [{"symbol": "T0", "net_4h_pct": 5.0}, {"symbol": "T1", "net_4h_pct": -5.0}])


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

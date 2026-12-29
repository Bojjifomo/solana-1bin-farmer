"""Coin Lab history: runs compiled from the journal, one vote per token, and charts kept after removal (offline)."""
from __future__ import annotations

import json
import random
import unittest

from farmer.core import coin_lab
from farmer.core.lab_history import METHODS, compile_runs, cycles, report, verdict
from farmer.tests.test_arena_web import WebCase
from farmer.tests.test_coin_lab import LabCase
from farmer.tests.test_paper_sim import T0


def closed(lab, variant, pct, *, mint="M1", hours=2.0, start=T0, measured=True, **kw):
    return {"kind": "lab", "lab_id": lab, "variant": variant, "symbol": mint, "pool": f"P{lab}", "token_mint": mint, "initial_sol": 0.5,
            "pnl_sol": 0.5 * pct / 100, "gross_fee_sol": 0.01, "opened_at": start, "closed_at": start + 3600 * hours,
            "measured": measured, "close_reason": "Lab stopped", "rebalance_count": 2, **kw}


class TestCompile(unittest.TestCase):
    def test_a_token_votes_once_with_its_longest_fairly_measured_run(self):
        rows = [closed("a", "flip-1", 4), closed("a", "flip-1", -1), closed("a", "swap-1", 1),
                closed("b", "flip-1", 50, hours=1.5), closed("c", "flip-1", 99, hours=9, measured=False),
                closed("d", "flip-1", 70, mint="M2", hours=0.5), closed("e", "flip-1", -2, mint="M3"),
                {**closed("s", "once", 80, mint="M4")}]  # Model Study rows share the journal kind.
        out = compile_runs(rows, [])
        self.assertEqual({r["id"]: r["counted"] for r in out["runs"]}, {"a": True, "b": False, "c": False, "d": False, "e": True})
        self.assertEqual((out["coins"], out["unmeasured"], out["short"]), (2, 1, 1))
        flip = next(m for m in out["methods"] if m["key"] == "flip-1")
        self.assertEqual((flip["n"], flip["median_pct"], flip["win_pct"], flip["worst_pct"], flip["best_on"]), (2, 0.5, 50, -2, 1))
        auto = next(m for m in out["methods"] if m["key"] == "auto")
        self.assertEqual((auto["n"], auto["median_pct"]), (2, 0))  # AUTO stayed in SOL, which is a result too.

    def test_verdict_needs_coins_and_a_clear_side(self):
        self.assertEqual(verdict([5.0] * 9), "too few coins")
        self.assertEqual(verdict([3.0 + i / 10 for i in range(20)]), "clear profit")
        self.assertEqual(verdict([-3.0 - i / 10 for i in range(20)]), "clear loss")
        rng = random.Random(1)
        self.assertEqual(verdict([rng.gauss(0, 5) for _ in range(30)]), "unclear")

    def test_empty_history_and_report(self):
        empty = compile_runs([], [])
        self.assertEqual((empty["coins"], len(empty["methods"]), empty["runs"]), (0, len(METHODS), []))
        self.assertIn("no coins", report({"history": empty, "feed_error": None}))
        text = report({"history": compile_runs([closed("a", "flip-1", 4)], []), "feed_error": None})
        self.assertIn("flip-1: median +4.00%", text)

    def test_cycles_are_newest_first_for_one_coin(self):
        rows = [closed("a", "flip-1", 1), closed("a", "flip-1", 2, start=T0 + 99), closed("b", "flip-1", 3)]
        self.assertEqual([c["net_pct"] for c in cycles(rows, "a")], [2, 1])


class TestChart(LabCase):
    def test_ranges_follow_the_position_and_survive_removal(self):
        coin = self.start()
        for active in (0, 0, 0, -2, -2, -2, -2, -2):
            self.tick(active, dt=61)
        chart = self.lab.chart(coin["id"])
        self.assertGreater(len(chart["prices"]), 5)
        ranges = chart["lanes"]["flip-1"]["ranges"]
        self.assertEqual([r[4] for r in ranges][:2], ["bid", "ask"])
        self.assertEqual(ranges[0][1], ranges[1][0])  # One ends where the next begins.
        self.assertIsNone(ranges[-1][1])
        self.assertLess(ranges[0][2], ranges[0][3])
        live = compile_runs(self.lab.journal.lab_cycles(), self.lab.view(self.now)["coins"])
        self.assertEqual((len(live["runs"]), live["runs"][0]["running"], live["runs"][0]["measured"]), (1, True, False))

        self.lab.stop(coin["id"])
        self.tick(-2)
        before = compile_runs(self.lab.journal.lab_cycles(), self.lab.view(self.now)["coins"])["runs"][0]
        self.lab.remove(coin["id"])
        after = compile_runs(self.lab.journal.lab_cycles(), [])["runs"][0]
        self.assertEqual(after["id"], coin["id"])
        for key, net in before["nets"].items():
            self.assertAlmostEqual(after["nets"].get(key, 0), net, places=2, msg=key)
        self.assertEqual(self.lab.chart(coin["id"])["prices"][:len(chart["prices"])], chart["prices"])
        self.assertEqual(self.lab.chart("../../settings"), {"prices": [], "lanes": {}})

    def test_a_batched_feed_is_read_once_for_all_coins(self):
        reads = []
        self.lab.feed.refresh = lambda infos, now, cap: reads.append(len(infos))
        self.assertTrue(self.start()["measured"])
        self.start(pool="POOL2", token_mint="MINT2")
        self.lab.feed.active["POOL2"] = 0
        self.tick()
        self.assertEqual(reads, [2])

    def test_state_saved_by_an_older_version_still_runs(self):
        coin = self.start()
        self.tick()
        data = json.loads(self.lab.path.read_text())
        for key in ("prices", "measured"):
            del data["coins"][0][key]
        for lane in (*data["coins"][0]["lanes"].values(), *data["coins"][0]["holds"].values()):
            del lane["ranges"]
        self.lab.path.write_text(json.dumps(data))
        self.lab = self.make()
        self.tick()
        self.assertIsNone(self.lab.error)
        self.assertFalse(self.lab.view()["coins"][0]["measured"])
        self.assertTrue(self.lab.chart(coin["id"])["lanes"]["flip-1"]["ranges"])


class TestApi(WebCase):
    def test_endpoints(self):
        self.runtime.journal.record(closed("0123abcd", "flip-1", 4))
        self.assertEqual(self.req("/api/lab")[1]["history"]["coins"], 1)
        self.assertEqual(len(self.req("/api/lab/coin?id=0123abcd")[1]["cycles"]), 1)
        self.assertEqual(self.req("/api/lab/coin?id=../x")[1]["prices"], [])
        self.assertIn("Coin Lab report", self.req("/api/lab/report")[1]["report"])
        self.assertEqual(self.req("/api/study/coins")[1]["coins"], [])
        self.assertTrue(hasattr(self.runtime.lab.feed, "refresh"))
        self.assertIs(self.runtime.lab.feed.usage, self.runtime.arena.usage)


if __name__ == "__main__":
    unittest.main()

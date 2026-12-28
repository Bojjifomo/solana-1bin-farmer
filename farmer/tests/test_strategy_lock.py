"""Graduation gate and strategy lock (pure, offline)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from farmer.core.strategy_lock import StrategyLock, bootstrap_p, entry_blocks, graduate, metrics, stress_badge


def row(i, pnl, token=None, flags=(), opened=None):
    return {"cycle_id": f"c{i:04}", "token_mint": token or f"T{i % 6}", "opened_at": opened or 1000 + i * 100,
            "closed_at": 1050 + i * 100, "initial_sol": 0.5, "true_net_pnl_sol": pnl, "flags": list(flags)}


def good(n, start=0, tokens=6, prefix="T"):
    return [row(i, 0.01 if i % 4 else -0.004, f"{prefix}{i % tokens}") for i in range(start, start + n)]


def verdict(rows, **kw):
    return graduate(rows, bankroll_sol=2.0, **kw)


def failed(result):
    return {c["key"] for c in result["checks"] if not c["ok"]}


class TestGate(unittest.TestCase):
    def test_sample_gate(self):
        self.assertEqual(verdict([])["status"], "NOT_ENOUGH_DATA")
        self.assertEqual(verdict(good(19))["status"], "NOT_ENOUGH_DATA")
        self.assertEqual(verdict(good(40, tokens=4))["status"], "NOT_ENOUGH_DATA")
        self.assertEqual(verdict(good(20))["status"], "QUALIFIED")

    def test_one_lucky_token_or_cycle_cannot_qualify(self):
        lucky = [row(i, 0.5 if i == 3 else -0.001) for i in range(20)]
        self.assertEqual(failed(verdict(lucky)) & {"loto", "loco"}, {"loto", "loco"})
        token = [row(i, 0.05 if i % 6 == 0 else -0.004) for i in range(20)]
        self.assertIn("loto", failed(verdict(token)))
        self.assertEqual(verdict(token)["status"], "NOT_QUALIFIED")

    def test_profit_factor_and_drawdown(self):
        thin = [row(i, 0.010 if i % 2 else -0.009) for i in range(20)]
        self.assertIn("pf", failed(verdict(thin)))
        deep = [row(i, -0.05 if i < 5 else 0.05) for i in range(20)]
        self.assertEqual(failed(verdict(deep)), {"dd"})

    def test_no_losses_is_not_reported_as_infinity(self):
        m = metrics([row(i, 0.01) for i in range(20)], 2.0)
        self.assertIsNone(m["profit_factor"])
        json.dumps(m, allow_nan=False)
        self.assertEqual(verdict([row(i, 0.01) for i in range(20)])["status"], "QUALIFIED")

    def test_survivorship_guard(self):
        rows = good(30)
        for r in rows[:7]:
            r["flags"] = ["observation_gap"]
        self.assertIn("excluded", failed(verdict(rows)))
        informational = good(20)
        informational[0]["flags"] = ["fee_mode_assumed_input"]
        self.assertEqual(verdict(informational)["status"], "QUALIFIED")


class TestConfirmation(unittest.TestCase):
    def test_new_tokens_are_required(self):
        self.assertEqual(verdict(good(80))["status"], "QUALIFIED")
        self.assertEqual(verdict(good(20) + good(29, 20, 12, "N"))["status"], "QUALIFIED")
        result = verdict(good(20) + good(30, 20, 12, "N"))
        self.assertEqual(result["status"], "CONFIRMED")
        self.assertTrue(result["lockable"])

    def test_failed_confirmation_is_final(self):
        bad = [row(i, -0.004, f"N{i % 12}") for i in range(20, 50)]
        rows = good(20) + bad + good(100, 50, 20, "Z")
        result = verdict(rows)
        self.assertEqual(result["status"], "REJECTED")
        self.assertFalse(result["lockable"])

    def test_cycles_open_before_qualification_do_not_confirm(self):
        early = [row(i, 0.01, f"N{i % 12}", opened=1000) for i in range(20, 50)]
        self.assertEqual(verdict(good(20) + early)["status"], "QUALIFIED")

    def test_verdict_is_replayable_and_skip_changes_nothing(self):
        rows = [row(i, -0.003) for i in range(20)] + good(80, 20, 9, "Q") + good(60, 100, 15, "N")
        full, skip = verdict(rows), 0
        for n in range(0, len(rows) + 1, 7):
            skip = verdict(rows[:n], skip=skip)["scanned"]
        self.assertEqual(verdict(rows, skip=skip), full)

    def test_open_losers_block_the_lock(self):
        rows = good(20) + good(30, 20, 12, "N")
        result = verdict(rows, open_marks=[-1.0, None])
        self.assertEqual(result["status"], "CONFIRMED")
        self.assertFalse(result["lockable"])

    def test_bootstrap_keeps_tokens_whole(self):
        one_token = [row(i, 0.02, "BIG") for i in range(20)] + [row(i, -0.01, f"S{i}") for i in range(20, 32)]
        self.assertGreater(bootstrap_p(one_token), 0.10)
        self.assertIsNone(bootstrap_p([row(1, 1.0)]))
        self.assertEqual(bootstrap_p(one_token), bootstrap_p(one_token))

    def test_stress_badge_is_honest(self):
        self.assertEqual(stress_badge(metrics(good(5), 2.0)), "NOT_ENOUGH_DATA")
        self.assertEqual(stress_badge(metrics(good(20), 2.0)), "SURVIVES")
        self.assertEqual(stress_badge(metrics([row(i, -0.01) for i in range(20)], 2.0)), "FAILS")


class TestLock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = StrategyLock(Path(self.tmp.name))
        self.ok = {"lockable": True, "blockers": [], "status": "CONFIRMED"}
        self.no = {"lockable": False, "blockers": ["Status is QUALIFIED, not CONFIRMED"], "status": "QUALIFIED"}

    def lock(self, verdict=None, **kw):
        return self.store.lock(**{**dict(strategy_id="Av1", name="Strict", params={"bins": 1, "dry_run": False},
                                         verdict=verdict or self.ok, proof={"n": 1}, confirm=True), **kw})

    def test_needs_literal_confirmation_and_written_override(self):
        for confirm in (None, False, 1, "true"):
            with self.assertRaises(ValueError):
                self.lock(confirm=confirm)
        for reason in (None, "", "   short   "):
            with self.assertRaises(ValueError):
                self.lock(self.no, override_reason=reason)
        self.assertFalse(self.store.path.exists())
        entry = self.lock(self.no, override_reason="Small size test, risk accepted")
        self.assertEqual(entry["override_reason"], "Small size test, risk accepted")
        self.assertEqual(entry["status_at_lock"], "QUALIFIED")

    def test_never_carries_dry_run(self):
        self.assertNotIn("dry_run", self.lock()["params"])

    def test_history_is_append_only(self):
        first = self.lock()
        self.lock(strategy_id="Bv1")
        self.store.unlock()
        data = json.loads(self.store.path.read_text())
        self.assertIsNone(data["current"])
        self.assertEqual(data["history"][0], first)
        self.assertEqual(self.lock()["version"], 3)

    def test_tampering_or_corruption_fails_closed(self):
        self.lock()
        data = json.loads(self.store.path.read_text())
        data["current"]["params"]["bins"] = 5
        for text in (json.dumps(data), "{", "[]", '{"current": 1, "history": []}'):
            self.store.path.write_text(text)
            view = self.store.view()
            self.assertIsNone(view["current"])
            self.assertTrue(view["error"])
            with self.assertRaises(ValueError):
                self.lock()
            self.assertEqual(self.store.path.read_text(), text)

    def test_entry_rules_block_on_unknown_data(self):
        params = {"min_effective_ratio": 1.8, "min_wall_ratio": 1.5, "refuse_air_pocket": True}
        row = {"asym_pass": True, "effective_ratio": 2, "support_wall_ratio": 2, "air_pocket_risk": False}
        self.assertEqual(entry_blocks(params, row), [])
        for bad in ({"effective_ratio": None}, {"support_wall_ratio": None}, {"air_pocket_risk": None},
                    {"asym_pass": False}, {"hard_bans": ["x"]}):
            self.assertTrue(entry_blocks(params, {**row, **bad}))
        # Disabled indicator sentinels never block
        self.assertEqual(entry_blocks({**params, "min_trend_pct": -100.0, "supertrend_mult": 0.0}, row), [])
        # Enabled indicator gates fail closed on missing/unwarmed or bearish data
        st_params = {**params, "supertrend_mult": 1.5}
        self.assertTrue(entry_blocks(st_params, row))
        self.assertTrue(entry_blocks(st_params, {**row, "supertrend_bull": False}))
        self.assertEqual(entry_blocks(st_params, {**row, "supertrend_bull": True}), [])
        tr_params = {**params, "min_trend_pct": 0.5}
        self.assertTrue(entry_blocks(tr_params, row))
        self.assertTrue(entry_blocks(tr_params, {**row, "ema_trend_pct": 0.2}))
        self.assertEqual(entry_blocks(tr_params, {**row, "ema_trend_pct": 0.5}), [])


if __name__ == "__main__":
    unittest.main()

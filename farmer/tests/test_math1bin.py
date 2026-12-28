"""Unit tests for pure 1-bin math, screener hard gates, and limit evaluation."""
from __future__ import annotations

import unittest

from farmer.core.math1bin import (
    SUPERTREND_PERIOD,
    TREND_GATE_OFF,
    compute_1bin_metrics,
    compute_range_pct,
    dual_ema_trend_pct,
    ema_step,
    evaluate_limits,
    ev_edge_per_cross_pct,
    fee_binstep_ratio,
    supertrend_allows_entry,
    supertrend_should_exit,
    supertrend_step,
    trend_gate_allows_entry,
    trend_gate_should_pull_bid,
)
from farmer.core.screener import ActiveBinScreener, evaluate_pool, parse_meteora_pool, sample_offline_pools
from farmer.core.settings import SettingsStore


class TestMath1Bin(unittest.TestCase):
    def test_fee_binstep_ratio_and_ev_edge(self):
        # 100 bps / 2% fee = 2.0x ratio, positive EV edge
        self.assertAlmostEqual(fee_binstep_ratio(2.0, 100), 2.0)
        self.assertGreater(ev_edge_per_cross_pct(2.0, 100), 1.0)
        # 100 bps / 0.5% fee = 0.5x ratio, negative EV edge
        self.assertAlmostEqual(fee_binstep_ratio(0.5, 100), 0.5)
        self.assertLess(ev_edge_per_cross_pct(0.5, 100), 0.0)

    def test_range_pct(self):
        self.assertAlmostEqual(compute_range_pct(1, 100), 1.0)
        self.assertAlmostEqual(compute_range_pct(5, 100), 5.1, places=1)

    def test_active_bin_yield_dominates_total_tvl(self):
        # SKYNET-style pool: modest $33k 1h vol, $124k total TVL, but thin ~$4.9k active bin
        m = compute_1bin_metrics(
            base_fee_pct=2.0,
            bin_step_bps=100,
            pool_tvl_usd=124_000,
            vol_5m_usd=3_500,
            vol_1h_usd=33_000,
            mcap_usd=2_100_000,
            start_sol=1.0,
            sol_price_usd=150.0,
            onchain_active_bin_sol_eq=32.5,
            onchain_near3_sol_eq=45.0,  # ~$6,750 near-bin ±3 TVL
        )
        self.assertEqual(m.fee_binstep_ratio, 2.0)
        self.assertGreater(m.est_yield_1h_pct, 7.0)
        self.assertIn(m.tier, ("A+", "A"))

    def test_crowding_penalizes_score(self):
        base = compute_1bin_metrics(
            base_fee_pct=2.0, bin_step_bps=100, pool_tvl_usd=100_000,
            vol_5m_usd=5000, vol_1h_usd=35_000, mcap_usd=2_000_000, crowding_ratio=1.2,
        )
        crowded = compute_1bin_metrics(
            base_fee_pct=2.0, bin_step_bps=100, pool_tvl_usd=100_000,
            vol_5m_usd=5000, vol_1h_usd=35_000, mcap_usd=2_000_000, crowding_ratio=8.0,
        )
        self.assertLess(crowded.score, base.score)

    def test_evaluate_limits_tp_sl_tsl(self):
        ok, why = evaluate_limits(
            pnl_pct=21.0, peak_pnl_pct=21.0,
            take_profit_pct=20.0, stop_loss_pct=-10.0,
            trailing_stop_trigger_pct=10.0, trailing_stop_drop_pct=5.0,
        )
        self.assertTrue(ok)
        self.assertIn("TP", why)

        ok, why = evaluate_limits(
            pnl_pct=-10.5, peak_pnl_pct=2.0,
            take_profit_pct=20.0, stop_loss_pct=-10.0,
            trailing_stop_trigger_pct=10.0, trailing_stop_drop_pct=5.0,
        )
        self.assertTrue(ok)
        self.assertIn("SL", why)

        # TSL 5% after +10%: peak +14%, now +9% -> closes!
        ok, why = evaluate_limits(
            pnl_pct=9.0, peak_pnl_pct=14.0,
            take_profit_pct=20.0, stop_loss_pct=-10.0,
            trailing_stop_trigger_pct=10.0, trailing_stop_drop_pct=5.0,
        )
        self.assertTrue(ok)
        self.assertIn("TSL", why)

        # Below TSL trigger: peak +8%, now +2% -> stays open
        ok, _ = evaluate_limits(
            pnl_pct=2.0, peak_pnl_pct=8.0,
            take_profit_pct=20.0, stop_loss_pct=-10.0,
            trailing_stop_trigger_pct=10.0, trailing_stop_drop_pct=5.0,
        )
        self.assertFalse(ok)

    def test_causal_ema_trend_gate_and_disabled_sentinels(self):
        self.assertEqual(ema_step(None, 10.0, 12), 10.0)
        self.assertAlmostEqual(ema_step(10.0, 11.3, 12), 10.2, places=6)
        self.assertIsNone(dual_ema_trend_pct(None, 1.0))
        self.assertIsNone(dual_ema_trend_pct(1.0, 0.0))
        self.assertAlmostEqual(dual_ema_trend_pct(1.05, 1.0), 5.0, places=6)

        # Disabled sentinels (None or <= -99) are strict no-ops
        for off in (None, TREND_GATE_OFF, -100.0):
            self.assertTrue(trend_gate_allows_entry(None, off))
            self.assertTrue(trend_gate_allows_entry(-50.0, off))
            self.assertFalse(trend_gate_should_pull_bid(None, off))
            self.assertFalse(trend_gate_should_pull_bid(-50.0, off))

        # Active gate fails closed on None and uses hysteresis on resting-bid pull
        self.assertFalse(trend_gate_allows_entry(None, 0.5))
        self.assertFalse(trend_gate_allows_entry(0.49, 0.5))
        self.assertTrue(trend_gate_allows_entry(0.5, 0.5))
        self.assertFalse(trend_gate_should_pull_bid(0.30, 0.5))  # Within 0.25% hysteresis band
        self.assertTrue(trend_gate_should_pull_bid(0.24, 0.5))

    def test_causal_supertrend_step_and_gates(self):
        # Disabled sentinels (None or <= 0) never block entry or force exit
        for off in (None, 0.0, -1.5):
            self.assertTrue(supertrend_allows_entry(None, off))
            self.assertTrue(supertrend_allows_entry(False, off))
            self.assertFalse(supertrend_should_exit(None, off))
            self.assertFalse(supertrend_should_exit(False, off))

        self.assertFalse(supertrend_allows_entry(None, 1.5))
        self.assertFalse(supertrend_allows_entry(False, 1.5))
        self.assertTrue(supertrend_allows_entry(True, 1.5))
        self.assertFalse(supertrend_should_exit(None, 1.5))
        self.assertFalse(supertrend_should_exit(True, 1.5))
        self.assertTrue(supertrend_should_exit(False, 1.5))

        # Causal Wilder-ATR SuperTrend stays BULL on steady climb, flips BEAR on breakdown, then back to BULL
        st = None
        for i in range(SUPERTREND_PERIOD + 2):
            p = 1.0 + i * 0.02
            st = supertrend_step(st, p * 1.01, p * 0.99, p, period=SUPERTREND_PERIOD, mult=1.5)
        self.assertEqual(st["dir"], "BULL")
        self.assertEqual(st["count"], SUPERTREND_PERIOD + 2)
        st = supertrend_step(st, 1.20, 0.90, 0.92, period=SUPERTREND_PERIOD, mult=1.5)
        self.assertEqual(st["dir"], "BEAR")
        st = supertrend_step(st, 1.60, 1.30, 1.55, period=SUPERTREND_PERIOD, mult=1.5)
        self.assertEqual(st["dir"], "BULL")


class TestScreener(unittest.TestCase):
    def test_offline_screener_ranks_positive_ev_pools(self):
        import os
        import tempfile
        from pathlib import Path

        os.environ["FARMER_OFFLINE"] = "1"
        with tempfile.TemporaryDirectory() as td:
            cfg = SettingsStore(Path(td)).load()
            res = ActiveBinScreener().scan(cfg)
            pools = res["pools"]
            self.assertGreaterEqual(len(pools), 5)
            # Top pool should pass gates with ratio >= 1.5x
            self.assertTrue(pools[0]["passes_gates"])
            self.assertGreaterEqual(pools[0]["fee_binstep_ratio"], 1.5)
            # ETCHY (100 bps / 0.8% fee -> 0.8x ratio) should fail hard gate
            etchy = next(p for p in pools if p["symbol"] == "ETCHY")
            self.assertFalse(etchy["passes_gates"])

    def test_competing_cheaper_pool_fails_monopoly_gate(self):
        import tempfile
        from pathlib import Path
        from farmer.core.math1bin import classify_entry_setup

        self.assertEqual(
            classify_entry_setup(vol_5m_usd=9000, vol_1h_usd=40000, price_change_5m_pct=2.0, price_change_1h_pct=15.0),
            "PUMP_SPIKE",
        )
        self.assertEqual(
            classify_entry_setup(vol_5m_usd=4000, vol_1h_usd=35000, price_change_5m_pct=0.5, price_change_1h_pct=4.0),
            "POST_PUMP_SIDEWAYS",
        )
        self.assertEqual(
            classify_entry_setup(vol_5m_usd=4000, vol_1h_usd=35000, price_change_5m_pct=-8.0, price_change_1h_pct=-22.0),
            "FREEFALL",
        )

        with tempfile.TemporaryDirectory() as td:
            cfg = SettingsStore(Path(td)).load()
            skynet = parse_meteora_pool(sample_offline_pools()[0])
            cheaper_sibling = {**skynet, "pool": "CheaperPool999", "base_fee_pct": 0.5, "tvl_usd": 25_000.0}
            risk = {"verified": True, "tax_pct": 0, "is_token_2022": False}
            row_mono = evaluate_pool(skynet, cfg, siblings=[skynet], rug=risk, sample=True)
            row_comp = evaluate_pool(skynet, cfg, siblings=[skynet, cheaper_sibling], rug=risk, sample=True)
            self.assertTrue(row_mono["fee_monopoly"])
            self.assertTrue(row_mono["passes_gates"])
            self.assertFalse(row_comp["fee_monopoly"])
            self.assertFalse(row_comp["passes_gates"])
            self.assertFalse(row_comp["asym_pass"])
            self.assertLess(row_comp["score"], row_mono["score"])

    def test_asym_filter_verdict_and_unverified_live_separation(self):
        import os
        import tempfile
        from pathlib import Path

        os.environ["FARMER_OFFLINE"] = "1"
        with tempfile.TemporaryDirectory() as td:
            cfg = SettingsStore(Path(td)).load()
            res = ActiveBinScreener().scan(cfg)
            pools = res["pools"]

            asym_syms = {p["symbol"] for p in pools if p["asym_pass"]}
            self.assertIn("BROK", asym_syms)
            self.assertIn("SKYNET", asym_syms)
            self.assertNotIn("ETCHY", asym_syms)

            brok = next(p for p in pools if p["symbol"] == "BROK")
            self.assertIn(brok["verdict"], ("OPEN", "CAREFUL"))
            self.assertGreaterEqual(len(brok["checklist"]), 3)

            etchy = next(p for p in pools if p["symbol"] == "ETCHY")
            self.assertEqual(etchy["verdict"], "SKIP")

            # Live pool with unverified RugCheck stays fail-closed for LIVE (passes_gates=False)
            # while still surfacing as asym_pass=True for paper/discovery radar.
            skynet = parse_meteora_pool(sample_offline_pools()[0])
            unverified_row = evaluate_pool(
                skynet, cfg, siblings=[skynet], rug={"verified": False, "tax_pct": None}, sample=False
            )
            self.assertTrue(unverified_row["asym_pass"])
            self.assertIn(unverified_row["verdict"], ("OPEN", "CAREFUL"))
            self.assertFalse(unverified_row["passes_gates"])
            self.assertIsNone(unverified_row["tax_pct"])
            self.assertTrue(any(item["kind"] == "warn" for item in unverified_row["checklist"]))


if __name__ == "__main__":
    unittest.main()

"""Unit & API tests for Near-Bin ±3/±5 Depth, IL Breakeven Time, TA Engine, and Smart Telegram Alerts."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from farmer.core.math1bin import compute_1bin_metrics
from farmer.core.screener import ActiveBinScreener
from farmer.core.settings import SettingsStore
from farmer.core.ta import analyze_candles
from farmer.web.server import create_server


class TestNearBinAndTA(unittest.TestCase):
    def test_near_bin_il_breakeven_fast_vs_slow(self):
        # Thin ±3 near-bin TVL (~45 SOL = $6,750) with $9,000 5m vol -> FAST cover
        fast = compute_1bin_metrics(
            base_fee_pct=2.0, bin_step_bps=100, pool_tvl_usd=120_000,
            vol_5m_usd=9_000, vol_1h_usd=45_000, mcap_usd=2_000_000,
            start_sol=1.0, sol_price_usd=150.0, onchain_near3_sol_eq=45.0,
        )
        # Crowded ±3 near-bin TVL (500 SOL = $75,000) with $3,000 5m vol -> SLOW cover
        slow = compute_1bin_metrics(
            base_fee_pct=2.0, bin_step_bps=100, pool_tvl_usd=120_000,
            vol_5m_usd=3_000, vol_1h_usd=15_000, mcap_usd=2_000_000,
            start_sol=1.0, sol_price_usd=150.0, onchain_near3_sol_eq=500.0,
        )
        self.assertEqual(fast.il_breakeven_grade, "FAST")
        self.assertLess(fast.il_breakeven_min, 5.0)
        self.assertEqual(slow.il_breakeven_grade, "SLOW")
        self.assertGreater(slow.il_breakeven_min, 25.0)
        self.assertGreater(fast.score, slow.score)

    def test_ta_detects_pump_sideways_and_freefall(self):
        # Pump + volume spike
        pump = []
        p = 1.0
        for i in range(24):
            v = 1000 if i < 21 else 3200
            p = p * (1.002 if i < 18 else 1.015)
            pump.append({"open": p * 0.995, "high": p * 1.01, "low": p * 0.99, "close": p, "volume": v})
        res_pump = analyze_candles(pump)
        self.assertTrue(res_pump["ta_pass"])
        self.assertIn(res_pump["ta_signal"], ("PUMP_VOLUME", "IDEAL_SUPPORT"))

        # Freefall dump
        dump = []
        p = 1.0
        for i in range(24):
            p = p * (0.999 if i < 17 else 0.965)
            dump.append({"open": p * 1.01, "high": p * 1.015, "low": p * 0.985, "close": p, "volume": 2500})
        res_dump = analyze_candles(dump)
        self.assertFalse(res_dump["ta_pass"])
        self.assertEqual(res_dump["ta_signal"], "FREEFALL")

    def test_depth_endpoint_and_dual_alert_gate(self):
        os.environ["FARMER_OFFLINE"] = "1"
        with tempfile.TemporaryDirectory() as td:
            cfg = SettingsStore(Path(td)).load()
            sc = ActiveBinScreener()
            res = sc.scan(cfg)
            self.assertGreaterEqual(len(res["pools"][0]["bins_depth"]), 11)

            # Smart Telegram alert only fires for pools passing Math + IL Breakeven + TA
            alerts = sc.due_alerts(cfg)
            for a in alerts:
                self.assertTrue(a["passes_gates"])
                self.assertTrue(a["ta_pass"])
                self.assertLessEqual(a["il_breakeven_min"], cfg["alerts"]["max_il_breakeven_min"])

            server, runtime = create_server("127.0.0.1", 0, Path(td), start_daemon=False)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                pool_addr = res["pools"][0]["pool"]
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/pool/{pool_addr}/depth", timeout=5) as resp:
                    dp = json.loads(resp.read().decode())
                self.assertTrue(dp["ok"])
                self.assertEqual(len(dp["bins"]), 11)
            finally:
                runtime.stop()
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()

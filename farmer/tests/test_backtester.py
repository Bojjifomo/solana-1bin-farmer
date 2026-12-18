"""Unit & API tests for the 1-Bin Quantitative Open/Exit Backtester, Watchlist, and Activity Feed."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from farmer.core.backtester import run_strategy_matrix
from farmer.web.server import create_server


class TestBacktester(unittest.TestCase):
    def test_zero_swap_outperforms_naive_swap_and_low_fee_trap(self):
        res = run_strategy_matrix(bin_step_bps=100, base_fee_pct=2.0, bins=1, token_tax_pct=1.0)
        by_lbl = {s["label"]: s for s in res["summaries"]}
        wide = by_lbl["Zero-Swap + Wide Limits (TP 20%, SL -10%, TSL 5%@10%)"]
        naive = by_lbl["Naive Swap-on-Rebalance (LP Bot Standard)"]
        low_fee = by_lbl["Low-Fee Pool Trap (100bps / 0.5% Fee)"]

        self.assertGreater(wide["avg_pnl_pct"], naive["avg_pnl_pct"])
        self.assertGreater(wide["loro_ex_best_pct"], 0.0)
        self.assertLess(naive["avg_pnl_pct"], 0.0)
        self.assertGreater(wide["avg_pnl_pct"], low_fee["avg_pnl_pct"])
        self.assertEqual(len(res["optimal_regime_runs"]), 5)

    def test_backtest_watchlist_and_feed_endpoints(self):
        os.environ["FARMER_OFFLINE"] = "1"
        with tempfile.TemporaryDirectory() as td:
            server, runtime = create_server("127.0.0.1", 0, Path(td), start_daemon=False)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                # POST /api/backtest
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/backtest",
                    data=json.dumps({"bin_step_bps": 100, "base_fee_pct": 2.0, "bins": 1}).encode(),
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    bt = json.loads(resp.read().decode())
                self.assertTrue(bt["ok"])
                self.assertEqual(len(bt["summaries"]), 5)

                # POST /api/watchlist/toggle
                req2 = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/watchlist/toggle",
                    data=json.dumps({"pool": "SkyNetPool111"}).encode(),
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req2, timeout=5) as resp:
                    wl = json.loads(resp.read().decode())
                self.assertIn("SkyNetPool111", wl["watchlist"])

                # GET /api/feed
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/feed", timeout=5) as resp:
                    fd = json.loads(resp.read().decode())
                self.assertTrue(fd["ok"])
                self.assertGreaterEqual(len(fd["feed"]), 2)
            finally:
                runtime.stop()
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()

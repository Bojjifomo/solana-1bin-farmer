import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from farmer.core.backtester import replay_tape, stress_tape, validate_tape
from farmer.core.engine import FarmerEngine
from farmer.core.journal import JournalStore
from farmer.core.math1bin import microstructure
from farmer.core.recorder import TapeRecorder
from farmer.core.screener import ActiveBinScreener


class ResearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pool = dict(pool="p", token_mint="m", base_fee_pct=2, bin_step_bps=100,
                         observed_sol_usd=100, vol_1h_usd=50000, observed_at=100)
        self.dex = dict(pool_flow={"p": dict(buys=10, sells=10, volume=4000)},
                        agg_vol_5m=5000, price_usd=1, observed_at=100)
        self.chain = dict(ok=True, pool="p", tokenMint="m", binStep=100, activePrice=.01,
                          baseFeePct=2, volatilityAccumulator=10000, variableFeeControl=10000,
                          protocolFeePct=5, observedAt=100, slot=22, bins=[
                              dict(offset=i, binId=i, totalSolEq=d, solAmt=1)
                              for i, d in enumerate([2, 3, 5, 10])])
        for b in self.chain["bins"]:
            b["offset"] *= -1
            b["binId"] *= -1

    def measure(self, cfg=None, now=105):
        return microstructure(self.pool, self.dex, self.chain, cfg or {}, .5, now)

    def test_sdk_fee_units_and_geometry(self):
        r = self.measure()
        self.assertAlmostEqual(r["variable_fee_pct"], .01)
        self.assertEqual(r["support_wall_ratio"], 5)
        self.assertEqual(r["bin0_sol_share_pct"], 50)
        self.assertEqual(r["flow_symmetry"], 1)
        self.assertEqual(r["avg_swap_usd"], 200)
        self.assertEqual(r["route_share"], .8)
        self.assertEqual(r["refusal_reasons"], [])
        self.chain["effectiveFeePct"] = 2.5
        self.assertEqual(self.measure()["variable_fee_pct"], .5)
        self.chain["bins"][2]["totalSolEq"] = 0
        self.assertTrue(self.measure()["air_pocket_risk"])

    def test_missing_state_and_cost_refusal(self):
        self.assertIsNone(self.measure({"farmer": {"meteora_priority_fee_sol": 1}})["min_viable_sol"])
        self.chain.clear()
        r = self.measure()
        for field in ("support_wall_ratio", "effective_fee_pct", "bin0_sol_share_pct", "min_viable_sol"):
            self.assertIsNone(r[field])
        self.assertFalse(r["depth_verified"])
        self.assertRaises(ValueError, ActiveBinScreener().live_candidate, "p", .5, {})

    def test_stale_disagreement_and_one_way_flow(self):
        self.dex["price_usd"] = 2
        self.dex["pool_flow"]["p"].update(sells=0, buys=1)
        row = self.measure(now=300)
        self.assertTrue(row["toxicity_score"] > 75)
        self.assertEqual(len(row["refusal_reasons"]), 3)

    def test_crowding_same_bin_and_journal_compatibility(self):
        journal = JournalStore(self.root)
        old = {"symbol": "OLD", "pnl_sol": .1}
        journal.path.write_text(json.dumps(old) + "\n")
        engine = FarmerEngine(self.root, journal)
        task = engine.create_task(pool="p", symbol="A", token_mint="m", bin_step_bps=100, base_fee_pct=2)
        row = dict(self.measure(), pool="p", bins_depth=self.chain["bins"], oldest_observation=time.time())
        engine.observe_crowding(row, {})
        row["bins_depth"][1]["totalSolEq"] = 15
        engine.observe_crowding(row, {})
        self.assertFalse(task.crowding_exit)
        row["slot"] += 1
        engine.observe_crowding(row, {"microstructure": {"crowding_exit_enabled": True}})
        self.assertTrue(task.crowding_exit)
        self.assertEqual(task.close_reason, "crowding_exit")
        self.assertEqual(journal.list_entries()[-1], old)
        self.assertIn("OLD", journal.to_csv())

    def test_recorder_is_opt_in_offline_safe_and_forward_only(self):
        recorder = TapeRecorder(self.root)
        row = dict(self.measure(), pool="p", token_mint="m", bins_depth=self.chain["bins"])
        cfg = {"recorder": {"enabled": True, "markout_seconds": [60]}}
        recorder.record([row], cfg, 100)
        self.assertFalse(recorder.directory.exists())
        with patch("farmer.core.recorder.os.getenv", return_value=None):
            recorder.record([row], {}, 100)
            self.assertFalse(recorder.directory.exists())
            recorder.record([row], cfg, 100)
            recorder.record([{**row, "price_sol": .011}], cfg, 161)
        events = [json.loads(s) for s in next(recorder.directory.glob("*.jsonl")).read_text().splitlines()]
        self.assertNotIn("return_bps", events[0])
        self.assertAlmostEqual(events[-1]["return_bps"], 1000)
        self.assertEqual(events[-1]["observation_ts"], 100)
        self.assertEqual(replay_tape(events)["status"], "unscorable")

    def test_realized_cashflow_and_invalid_events(self):
        events = stress_tape(cycles=1)
        for e in events:
            e.update(bin_supply=2, owned_supply=1, base_fee_sol=.02, variable_fee_sol=.01,
                     priority_sol=.001, gas_sol=.001, slippage_sol=0, tax_sol=.001,
                     markout_price=.8, bin_price=1, mid=1)
        events[1]["bin_price"] = .9
        c = replay_tape(events)["cycles"][0]
        self.assertAlmostEqual(c["net_sol"], -.05 + .03 - .006)
        self.assertEqual(replay_tape(events[:1])["status"], "unscorable")
        events[0]["signal_ts"] = 10
        self.assertEqual(replay_tape(events)["status"], "unscorable")
        del events[0]["tax_sol"]
        self.assertEqual(replay_tape(events)["status"], "unscorable")

    def test_purged_walk_forward_and_mint_holdout(self):
        events = stress_tape()
        events[0]["markout_ts"] = 1e9
        result = validate_tape(events)
        self.assertTrue(result["synthetic"])
        self.assertEqual(result["validation_status"], "scored")
        self.assertEqual(len(result["loto"]), 5)
        for mint, fold in result["loto"].items():
            self.assertGreater(fold["count"], 0)
            for period in fold["folds"]:
                self.assertNotIn(mint, period["train_mints"])
                self.assertLess(period["trained_through"], period["cutoff"])
        wf = result["walk_forward"]
        self.assertEqual(len(wf["cycle_ci95"]), 2)
        self.assertGreaterEqual(wf["p99_drawdown_pct"], wf["p95_drawdown_pct"])
        self.assertEqual(wf["no_trade_ev_cycle_sol"], 0)

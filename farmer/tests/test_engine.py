"""Unit tests for Zero-Swap 1-Bin Farmer Engine (ping-pong, fee stacking, anti-whipsaw, top-up, limits, journal)."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from farmer.core.engine import FarmerEngine
from farmer.core.journal import JournalStore
from farmer.core.settings import SettingsStore


class TestFarmerEngine(unittest.TestCase):
    def setUp(self):
        os.environ["FARMER_OFFLINE"] = "1"
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.journal = JournalStore(self.data_dir)
        self.engine = FarmerEngine(self.data_dir, self.journal)
        self.cfg = SettingsStore(self.data_dir).load()

    def tearDown(self):
        self.tmp.cleanup()

    def test_zero_swap_pingpong_stacks_fees_and_compounds(self):
        task = self.engine.create_task(
            pool="SkyNetPool111111111111111111111111111111111",
            symbol="SKYNET",
            token_mint="SkyNetMint111111111111111111111111111111111",
            bin_step_bps=100,
            base_fee_pct=2.0,
            bins=1,
            start_sol=1.0,
            dry_run=True,
            entry_price=0.002,
            active_bin_id=100,
            rebalance_delay_sec=5,
        )
        self.assertEqual(task.side, "BID_SOL")
        self.assertEqual((task.lower_bin_id, task.upper_bin_id), (99, 99))

        # Tick 1: price drops to bin 99 -> enters OOR waiting (anti-whipsaw)
        r1 = self.engine.step_task(task.task_id, new_active_bin_id=99, new_price=0.00198, now_ts=1000,
            fill={"volume_sol": 10, "share": 0.1, "markout_bps": 5})
        self.assertEqual(r1["action"], "oor_waiting")

        # Tick 2: 6 seconds later still at bin 99 -> flips zero-swap to ASK_TOKEN [100..100]
        r2 = self.engine.step_task(task.task_id, new_active_bin_id=99, new_price=0.00198, now_ts=1006)
        self.assertEqual(r2["action"], "rebalanced_to_ask")
        t = self.engine.get_task(task.task_id)
        self.assertEqual(t.side, "ASK_TOKEN")
        self.assertAlmostEqual(t.fees_earned_sol, 0.02)
        self.assertAlmostEqual(t.paper_markout_sol, 0.0005)

        # Top-up while in ASK_TOKEN should queue in pending_topup_sol
        self.engine.topup_sol(task.task_id, 0.5)
        self.assertAlmostEqual(self.engine.get_task(task.task_id).pending_topup_sol, 0.5)

        # Tick 3 & 4: price bounces back up to bin 100 -> flips zero-swap back to BID_SOL with stacked fees + top-up!
        self.engine.step_task(task.task_id, new_active_bin_id=100, new_price=0.00200, now_ts=1020,
            fill={"volume_sol": 10, "share": 0.1, "markout_bps": 5})
        r4 = self.engine.step_task(task.task_id, new_active_bin_id=100, new_price=0.00200, now_ts=1026)
        self.assertEqual(r4["action"], "rebalanced_to_bid")
        t = self.engine.get_task(task.task_id)
        self.assertEqual(t.side, "BID_SOL")
        self.assertEqual(t.pending_topup_sol, 0.0)
        # Initial was 1.0 + 0.5 top-up = 1.5 SOL; compounded principal should exceed 1.5 SOL from 2% ping-pong fees!
        self.assertGreater(t.principal_sol, 1.52)
        self.assertGreater(t.pnl_sol, 0.02)

    def test_pause_resume_and_close_records_journal(self):
        task = self.engine.create_task(
            pool="BrokPool22222222222222222222222222222222222",
            symbol="BROK",
            token_mint="BrokMint22222222222222222222222222222222222",
            bin_step_bps=80,
            base_fee_pct=2.0,
            bins=1,
            start_sol=0.5,
            dry_run=True,
        )
        self.engine.pause_task(task.task_id)
        self.assertEqual(self.engine.get_task(task.task_id).status, "STOPPED")
        r = self.engine.step_task(task.task_id, new_active_bin_id=-2, new_price=0.98, now_ts=2000)
        self.assertEqual(r["action"], "paused")

        self.engine.resume_task(task.task_id)
        closed = self.engine.close_task(task.task_id, reason="Test exit")
        self.assertEqual(closed.status, "CLOSED")
        entries = self.journal.list_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["symbol"], "BROK")
        self.assertEqual(entries[0]["close_reason"], "Test exit")

    def test_auto_spawn_guardrails(self):
        cfg = self.cfg
        cfg["auto_spawn"]["enabled"] = True
        cfg["auto_spawn"]["max_tasks_per_day"] = 1
        ok, _ = self.engine.can_auto_spawn("PoolA", "MintA", cfg)
        self.assertTrue(ok)
        self.engine.create_task(
            pool="PoolA", symbol="A", token_mint="MintA",
            bin_step_bps=100, base_fee_pct=2.0, bins=1, start_sol=0.25, dry_run=True,
        )
        ok2, reason = self.engine.can_auto_spawn("PoolB", "MintB", cfg)
        self.assertFalse(ok2)
        self.assertIn("max 1 tasks/day", reason)


if __name__ == "__main__":
    unittest.main()

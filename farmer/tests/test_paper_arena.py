"""Arena scheduling, versions, persistence and RPC budget (fake feed, offline)."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from farmer.core.journal import JournalStore
from farmer.core.paper_arena import LiveFeed, PaperArena, built_in_presets, clean_params, eligible
from farmer.core.settings import SettingsStore
from farmer.tests.test_paper_sim import T0, obs


def row(pool="POOL", mint="MINT", **kw):
    return {"pool": pool, "symbol": pool, "token_mint": mint, "bin_step_bps": 100, "sol_is_x": False, "tax_pct": 0.0,
            "depth_verified": True, "onchain_verified": True, "tax_verified": True, "asym_pass": True, "hard_bans": [],
            "effective_ratio": 3.0, "support_wall_ratio": 2.0, "air_pocket_risk": False, "sample": False, **kw}


class FakeFeed:
    error = None

    def __init__(self):
        self.usage, self.active, self.seen = {}, {}, []

    def observe(self, info, *, now, cap, urgent=False, max_age=120.0):
        self.seen.append(info["pool"])
        active = self.active.get(info["pool"], 0)
        return None if active is None else obs(now - T0, active, pool=info["pool"], token_mint=info["token_mint"])


class ArenaCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        # The feed is fake, so nothing here can reach a network. Offline mode is tested on its own.
        os.environ.pop("FARMER_OFFLINE", None)
        self.dir = Path(self.tmp.name)
        self.cfg = SettingsStore(self.dir).base_config()
        self.cfg["arena"]["enabled"] = True
        self.cfg["farmer"]["rebalance_delay_sec"] = 0
        self.now = T0
        self.arena = self.make()

    def make(self):
        arena = PaperArena(self.dir, JournalStore(self.dir), feed=FakeFeed())
        return arena

    def tick(self, rows=None, dt=13, **kw):
        self.now += dt
        args = {"source": "live-meteora", "scan_age": 1, **kw}
        self.arena.tick([row()] if rows is None else rows, self.cfg, now=self.now, **args)


class TestArena(ArenaCase):
    def test_disabled_offline_stale_or_sample_data_never_trades(self):
        self.cfg["arena"]["enabled"] = False
        self.tick()
        self.cfg["arena"]["enabled"] = True
        self.tick(source="offline-sample")
        self.tick(scan_age=500)
        with mock.patch.dict(os.environ, FARMER_OFFLINE="1"):
            self.tick()
        self.assertEqual((self.arena.cycles, self.arena.feed.seen), ([], []))

    def test_unknown_tax_depth_or_ban_is_never_eligible(self):
        self.assertTrue(eligible(row()))
        for bad in ({"tax_verified": False}, {"depth_verified": False}, {"onchain_verified": False},
                    {"asym_pass": False}, {"hard_bans": ["rug"]}, {"sample": True}):
            self.assertFalse(eligible(row(**bad)))

    def test_presets_share_pools_and_both_ledgers(self):
        rows = [row(f"P{i}", f"M{i}") for i in range(7)] + [row("P0b", "M0")]
        self.tick(rows)
        self.assertEqual(len(self.arena.pools), 4)
        self.assertEqual(len(self.arena.cycles), 4 * 4 * 2)
        self.assertEqual(len(self.arena.feed.seen), 4)

    def test_preset_entry_rules_differ(self):
        self.tick([row(support_wall_ratio=1.0)])
        self.assertEqual({c.strategy_id for c in self.arena.cycles}, {"Bv1", "Dv1"})

    def test_cycle_closes_once_with_replay_proof_and_cooldown(self):
        self.tick()
        for active in (0, -3, -4, -20, -30, -30):
            self.arena.feed.active["POOL"] = active
            self.tick()
        rows = self.arena.journal.arena_cycles()
        self.assertEqual(len(rows), 8)
        for r in rows:
            self.assertNotIn("replay_mismatch", r["flags"])
            self.assertAlmostEqual(r["replay_net_sol"], r["true_net_pnl_sol"], delta=1e-8)
            for key in ("wall_ratio", "bin0_skew", "crowding_ratio", "active_bin_tvl", "effective_fee_pct",
                        "onchain_verified"):
                self.assertIsNotNone(r["entry"][key], key)
        self.assertEqual(self.arena.cycles, [])
        self.assertEqual(self.arena.journal.list_entries(), [])
        self.assertTrue(list((self.dir / "paper_fills").glob("*.jsonl")))
        self.tick(dt=3700)
        self.assertEqual(len(self.arena.cycles), 8)

    def test_stop_drains_open_cycles(self):
        self.tick()
        self.tick()
        self.cfg["arena"]["enabled"] = False
        self.arena.feed.active["POOL"] = -40
        self.tick()
        self.tick()
        self.assertEqual(len(self.arena.journal.arena_cycles()), 8)
        self.tick(dt=9999)
        self.assertEqual(self.arena.cycles, [])

    def test_restart_resumes_and_never_double_counts(self):
        self.tick()
        self.tick()
        before = [c.to_dict() for c in self.arena.cycles]
        self.arena = self.make()
        self.assertEqual([c.to_dict() for c in self.arena.cycles], before)
        stale = self.arena.path.read_text()
        self.arena.feed.active["POOL"] = -40
        self.tick()
        self.tick()
        self.arena.path.write_text(stale)  # As if the process died right after journaling.
        self.arena = self.make()
        self.assertEqual(self.arena.cycles, [])
        self.assertEqual(len(self.arena.journal.arena_cycles()), 8)

    def test_corrupt_state_refuses_to_run_and_keeps_the_file(self):
        self.arena.path.write_text("{broken")
        self.arena = self.make()
        self.tick()
        self.assertEqual(self.arena.path.read_text(), "{broken")
        self.assertIn("unreadable", self.arena.publish(self.cfg)["error"])

    def test_silent_pool_is_settled_as_excluded(self):
        self.tick()
        self.tick()
        self.arena.feed.active["POOL"] = None
        self.tick(dt=4000)
        rows = self.arena.journal.arena_cycles()
        self.assertEqual(len(rows), 8)
        self.assertTrue(all("observation_gap" in r["flags"] for r in rows))

    def test_any_change_that_shapes_results_starts_a_new_version(self):
        self.arena.publish(self.cfg)
        self.cfg["farmer"]["default_limits"]["stop_loss_pct"] = -12.0
        ids = [p["strategy_id"] for p in self.arena.publish(self.cfg)["presets"]]
        self.assertEqual(ids, ["Av1", "Bv1", "Cv1", "Dv2"])
        self.cfg["farmer"]["jupiter_slippage_pct"] = 1.0
        ids = [p["strategy_id"] for p in self.arena.publish(self.cfg)["presets"]]
        self.assertEqual(ids, ["Av2", "Bv2", "Cv2", "Dv3"])
        custom = self.arena.edit_control({"stop_loss_pct": -4}, self.cfg, "Tight")
        self.assertEqual((custom["strategy_id"], custom["custom"]), ("Dv4", True))
        with self.assertRaises(ValueError):
            self.arena.edit_control({"stop_loss_pct": -4}, self.cfg)
        self.assertEqual(self.arena.edit_control(None, self.cfg)["strategy_id"], "Dv5")

    def test_running_cycles_keep_their_entry_assumptions(self):
        self.tick()
        frozen = dict(self.arena.cycles[0].costs)
        self.cfg["farmer"]["jupiter_slippage_pct"] = 0.1
        self.tick()
        self.assertEqual(self.arena.cycles[0].costs, frozen)

    def test_params_are_validated(self):
        base = built_in_presets(self.cfg)["A"]["params"]
        for bad in ({"bins": 9}, {"bins": 1.5}, {"stop_loss_pct": 5}, {"stop_loss_pct": float("nan")}, {"nope": 1},
                    {"max_hold_hours": None}, {"refuse_air_pocket": "yes"}, {"crowding_drop_pct": 0},
                    {"min_trend_pct": -101}, {"min_trend_pct": 101}, {"supertrend_mult": -0.5}, {"supertrend_mult": 25}):
            with self.assertRaises(ValueError, msg=str(bad)):
                clean_params(bad, base)
        ok = clean_params({"min_trend_pct": -100, "supertrend_mult": 1.5}, base)
        self.assertEqual((ok["min_trend_pct"], ok["supertrend_mult"]), (-100.0, 1.5))
        cleared = clean_params({"min_trend_pct": None, "supertrend_mult": ""}, ok)
        self.assertEqual((cleared["min_trend_pct"], cleared["supertrend_mult"]), (None, None))

    def test_supertrend_entry_gate_warms_up_and_seeds_preset_d(self):
        self.arena.edit_control({"supertrend_mult": 1.5, "min_trend_pct": -100.0}, self.cfg, "SuperTrend")
        # Row blocks A/B/C (effective_ratio < 1.8) so only Preset D can trade it once SuperTrend warms up.
        only_d = [row(effective_ratio=1.2, support_wall_ratio=0.5)]
        self.tick(only_d, dt=300)
        self.assertEqual(list(self.arena.pools), ["POOL"])
        self.assertEqual(self.arena.cycles, [])  # Blocked while SuperTrend is unwarmed.
        for step in range(1, 6):
            self.arena.feed.active["POOL"] = step
            self.tick(only_d, dt=300)
        # A transient stale scan (> max_age_sec) must NOT wipe accumulated warmup bars.
        self.tick(only_d, dt=150, scan_age=180)
        self.assertEqual(len(self.arena._bars["POOL"]["bars"]), 5)
        for step in range(6, 12):
            self.arena.feed.active["POOL"] = step
            self.tick(only_d, dt=300)
        d_cycles = [c for c in self.arena.cycles if c.strategy_id.startswith("D")]
        self.assertEqual(len(d_cycles), 2)
        self.assertTrue(all(c.st_state and c.st_state["dir"] == "BULL" for c in d_cycles))

    def test_legacy_presets_without_indicator_keys_keep_versions_and_remain_editable(self):
        self.arena.publish(self.cfg)
        self.arena.edit_control({"stop_loss_pct": -5.0}, self.cfg, "LegacyCustom")
        saved = json.loads(self.arena.path.read_text(encoding="utf-8"))
        for preset in saved["presets"].values():
            preset["params"].pop("min_trend_pct", None)
            preset["params"].pop("supertrend_mult", None)
        self.arena.path.write_text(json.dumps(saved), encoding="utf-8")
        self.arena = self.make()
        ids = [p["strategy_id"] for p in self.arena.publish(self.cfg)["presets"]]
        self.assertEqual(ids, ["Av1", "Bv1", "Cv1", "Dv2"])
        # Disabled sentinel edits on legacy preset are no-ops and keep version history.
        with self.assertRaises(ValueError):
            self.arena.edit_control({"min_trend_pct": -100.0, "supertrend_mult": 0.0}, self.cfg)
        # Enabling SuperTrend on legacy custom Preset D succeeds without Unknown preset fields.
        updated = self.arena.edit_control({"supertrend_mult": 1.5}, self.cfg, "LegacyPlusST")
        self.assertEqual((updated["strategy_id"], updated["params"]["supertrend_mult"]), ("Dv3", 1.5))

    def test_lock_needs_the_current_version_and_never_edits_settings(self):
        self.arena.publish(self.cfg)
        with self.assertRaises(ValueError):
            self.arena.lock_strategy("Av9", self.cfg, True, "long enough reason")
        with self.assertRaises(ValueError):
            self.arena.lock_strategy("Av1", self.cfg, True, "")
        entry = self.arena.lock_strategy("Av1", self.cfg, True, "long enough reason")
        self.assertEqual(entry["status_at_lock"], "NOT_ENOUGH_DATA")
        self.assertFalse((self.dir / "settings.json").exists())


class TestLiveFeed(unittest.TestCase):
    INFO = {"pool": "P", "token_mint": "M", "bin_step_bps": 100, "sol_is_x": False, "tax_pct": 0.0}

    def feed(self, chain_calls=3, price=0.001):
        self.calls = 0

        def inspect(pool):
            self.calls += 1
            return {"ok": True, "pool": "P", "tokenMint": "M", "binStep": 100, "solIsX": False, "activeBinId": 7,
                    "activePrice": 0.001, "observedAt": self.now, "baseFeePct": 1, "effectiveFeePct": 2,
                    "protocolFeePct": 5, "rpc": {"calls": chain_calls},
                    "bins": [{"binId": i, "solAmt": 1.0, "totalSolEq": 1.0} for i in range(2, 13)]}

        meta = {"current_price": price, "pool_config": {"collect_fee_mode": 1}, "token_y": {"price": 200},
                "volume": {"30m": 4000}}
        return LiveFeed(inspect=inspect, get_pool=lambda _: meta)

    def test_verified_read_carries_fee_mode_and_volume(self):
        self.now = T0 + 43200
        feed = self.feed()
        seen = feed.observe(self.INFO, now=self.now, cap=1000)
        self.assertEqual((seen.fee_mode, seen.volume_30m_sol, seen.verified), (1, 20.0, True))
        self.assertEqual(feed.usage["calls"], 3)

    def test_daily_cap_is_hard_and_falls_back_to_price_only(self):
        self.now = 1_800_057_600.0 + 80_000
        feed = self.feed(chain_calls=10, price=0.001 * 1.01**-3)
        results = [feed.observe(self.INFO, now=self.now, cap=60, urgent=True) for _ in range(20)]
        self.assertLessEqual(feed.usage["calls"], 60)
        self.assertEqual(self.calls, 5)
        self.assertFalse(results[-1].verified)
        self.assertEqual((results[-1].active_bin, results[-1].bins, results[-1].effective_fee_pct), (4, None, 2.0))
        late = feed.observe(self.INFO, now=self.now + 500, cap=60, urgent=True)
        self.assertIsNone(late.effective_fee_pct)
        self.assertIn("budget", feed.error)
        self.now += 86400
        self.assertTrue(feed.observe(self.INFO, now=self.now, cap=60, urgent=True).verified)

    def test_routine_reads_are_paced_but_landings_are_not(self):
        self.now = 1_800_057_600.0 + 864
        feed = self.feed(chain_calls=100)
        self.assertTrue(feed.observe(self.INFO, now=self.now, cap=1000).verified)
        self.assertFalse(feed.observe(self.INFO, now=self.now, cap=1000).verified)
        self.assertTrue(feed.observe(self.INFO, now=self.now, cap=1000, urgent=True).verified)

    def test_failed_reads_are_still_charged(self):
        feed = LiveFeed(inspect=lambda _: {"ok": False}, get_pool=lambda _: {})
        self.assertIsNone(feed.observe(self.INFO, now=T0, cap=50_000))
        self.assertEqual(feed.usage["calls"], LiveFeed.FALLBACK_CALLS)
        self.assertIn("SOLANA_RPC_URL", feed.error)


class TestJournalSplit(unittest.TestCase):
    def test_paper_and_live_files_are_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = JournalStore(Path(tmp))
            store.path.write_text(json.dumps({"task_id": "old", "dry_run": True, "pnl_sol": 1}) + '\n{"torn": ')
            store.record({"task_id": "live", "dry_run": False, "pnl_sol": 0.1})
            store.record({"task_id": "paper", "dry_run": True, "pnl_sol": 0.2})
            store.record({"kind": "arena", "dry_run": True, "pnl_sol": 99})
            self.assertEqual({r["task_id"] for r in store.list_entries()}, {"old", "live", "paper"})
            summary = store.summary()
            self.assertEqual(summary["live"]["total_pnl_sol"], 0.1)
            self.assertEqual((summary["live_tasks"], summary["dry_run_tasks"]), (1, 2))
            self.assertNotIn("paper", store.path.read_text())
            with self.assertRaises(ValueError):
                store.record({"pnl_sol": float("nan")})


if __name__ == "__main__":
    unittest.main()

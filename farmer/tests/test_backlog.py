"""Backlog, report redaction, daily deletion and the live rehearsal guardrails (offline)."""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from farmer.core import node_bridge, rehearsal
from farmer.core.backlog import Backlog, CodeWatch, redact
from farmer.core.rehearsal import rehearse, simulate_open
from farmer.tests.test_arena_web import WebCase

KEY = "5" + "KQwrPbwdL6PhXujxW37FSSQZ1JiwsST4cqQzDeyXtP79zkvFD3" * 2
MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
OWNER = "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"


class TestRedaction(unittest.TestCase):
    def test_secrets_never_survive(self):
        env = {"SOLANA_RPC_URL": "https://cool-name.quiknode.pro/abcdef123456/", "HELIUS_API_KEY": "hel-123456-key",
               "TELEGRAM_BOT_TOKEN": "123456789:AAabcdefghijklmnopqrstuvwxyz0123456"}
        with mock.patch.dict(os.environ, env):
            for text in (f"key {KEY}", f"SOLANA_PRIVATE_KEY={KEY}", json.dumps(list(range(64))), env["SOLANA_RPC_URL"],
                         "GET https://mainnet.helius-rpc.com/?api-key=zzz999zzz999 failed", "api-key=zzz999zzz999",
                         "bot 987654321:BBabcdefghijklmnopqrstuvwxyz0123456", env["HELIUS_API_KEY"],
                         {"token": env["TELEGRAM_BOT_TOKEN"]}, "https://unknown.example/v2/zzz999zzz999"):
                out = redact(text, 5000)
                for secret in (KEY[:20], KEY[-20:], "zzz999", "abcdef123456", "hel-123456", "abcdefghijkl", "40, 41, 42"):
                    self.assertNotIn(secret, out, text)

    def test_useful_details_survive(self):
        self.assertIn(MINT, redact(f"mint {MINT}"))
        self.assertIn("lite-api.jup.ag/swap/v1/quote", redact("GET https://lite-api.jup.ag/swap/v1/quote?a=1 failed"))
        self.assertNotIn(str(Path.home()) + "/x", redact(f"{Path.home()}/x"))


class TestBacklog(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.now = Path(tmp.name), time.mktime((2027, 1, 5, 23, 59, 0, 0, 0, -1))
        self.log = self.make()

    def make(self):
        return Backlog(self.dir, clock=lambda: self.now)

    def test_the_file_only_ever_holds_today(self):
        self.log.note("broken button")
        self.log.issue("x", "boom")
        self.assertEqual(self.make().view()["notes"][0]["text"], "broken button")
        self.now += 120
        restarted = self.make()
        self.assertNotIn("broken", self.log.path.read_text())
        self.assertEqual((restarted.view()["notes"], restarted.view()["issues"]), ([], []))
        self.log.action("A", "new day")  # A process that stayed up rolls over by itself.
        self.assertEqual((self.log.day, self.log.notes), ("2027-01-06", []))

    def test_repeats_are_counted_and_everything_is_capped(self):
        for i in range(500):
            self.log.issue("feed", f"timeout after {i} ms")
            self.log.action("A", f"{i}")
            self.log.step(f"s{i}", 1)
        view = self.log.view()
        self.assertEqual([(i["count"], i["msg"]) for i in view["issues"]], [(500, "timeout after 499 ms")])
        self.assertEqual((len(view["actions"]), len(view["steps"])), (300, 80))
        for i in range(150):
            self.log.issue(f"area{i}", "x" * 1000)
        self.assertEqual(len(self.log.issues), 100)
        self.assertLess(len(self.log.report({"a": "b" * 5000})), 25_000)

    def test_timing_passes_results_and_errors_through(self):
        self.assertEqual(self.log.timed("a", lambda x: x + 1, 1), 2)
        self.assertEqual(self.log.timed("chain.read", lambda: {"ok": False, "error": "rpc down"})["error"], "rpc down")
        with self.assertRaises(KeyError):
            self.log.timed("b", lambda: {}["missing"])
        areas = {i["area"]: i for i in self.log.view()["issues"]}
        self.assertEqual(areas["chain.read"]["msg"], "rpc down")
        self.assertIn("test_backlog.py", areas["b"]["detail"])

    def test_findings_name_slow_and_failing_steps(self):
        for _ in range(6):
            self.log.step("loop.positions", 9000)
            self.log.step("chain.read", 100, ok=False)
            self.log.step("jupiter.quote", 100)
        self.log.step("live.open_bid", 100, ok=False)
        text = " ".join(self.log.findings())
        for part in ("loop.positions is slow", "chain.read failed 6 of 6", "live.open_bid failed 1 of 1"):
            self.assertIn(part, text)
        self.assertNotIn("jupiter", text)

    def test_a_damaged_file_or_full_disk_never_raises(self):
        self.log.path.write_text("{")
        log = self.make()
        with mock.patch("farmer.core.backlog.atomic_write_text", side_effect=OSError("full")):
            log.issue("a", "b")
            log.action("a", "b")
            log.step("a", 1)
        self.assertEqual(len(log.issues), 1)

    def test_code_watch_sees_a_pull_without_a_restart(self):
        (self.dir / "a.py").write_text("1")
        watch = CodeWatch(self.dir)
        self.assertFalse(watch.stale())
        (self.dir / "a.py").write_text("22")
        watch._checked = (0.0, False)
        self.assertTrue(watch.stale())


class TestRehearsal(unittest.TestCase):
    ROW = {"pool": "POOL", "symbol": "ABC", "token_mint": MINT, "sol_is_x": False}

    def run_it(self, wallet=None, chain=None, sim=None, cost=1.0, **kw):
        self.sim = mock.Mock(return_value=sim or {"ok": True, "rpc": {"calls": 12}})
        env = {"FARMER_OFFLINE": "0"}
        with mock.patch.dict(os.environ, env), mock.patch.object(node_bridge, "executor_ready", return_value=(True, "ready")), \
                mock.patch.object(node_bridge, "wallet_status", return_value=wallet or {"ok": True, "configured": False}), \
                mock.patch.object(node_bridge, "inspect_active_bin", return_value=chain or {
                    "ok": True, "activeBinId": 1, "effectiveFeePct": 2.0}):
            res = rehearse(self.ROW, 0.5, {}, simulate=self.sim, quote=lambda *a: cost,
                           pool_meta=lambda pool: {"current_price": 0.001, "token_x": {"decimals": 6}}, **kw)
        return {s["name"]: s for s in res["steps"]}

    def test_every_step_reports_its_own_result(self):
        steps = self.run_it(owner=OWNER)
        self.assertEqual({k: s["status"] for k, s in steps.items()}, {
            "Executor installed": "ok", "RPC": "warn", "Wallet": "warn", "Read pool": "ok",
            "Build and simulate open": "ok", "Exit route": "ok", "Speed against paper": "ok"})
        steps = self.run_it(wallet={"ok": True, "configured": True, "pubkey": OWNER, "balanceSol": 0.1},
                            sim={"ok": False, "error": "confirmation_unknown"}, cost=None)
        self.assertEqual([steps[k]["status"] for k in ("Wallet", "Build and simulate open", "Exit route")], ["fail"] * 3)
        self.assertEqual(self.sim.call_args[0][1], OWNER)
        self.assertEqual(self.run_it()["Build and simulate open"]["status"], "skip")

    def test_it_can_only_ever_ask_for_a_dry_run(self):
        with mock.patch.object(rehearsal.node_bridge, "run_executor", return_value={"ok": True}) as run:
            simulate_open("POOL", OWNER, 0.5, 1, {})
        args = run.call_args[0][0]
        self.assertIn("--dry-run", args)
        for flag in ("--live", "--intent"):
            self.assertNotIn(flag, args)

    def test_a_pasted_private_key_or_offline_mode_is_refused(self):
        with self.assertRaisesRegex(ValueError, "private key"):
            self.run_it(owner=KEY)
        with mock.patch.dict(os.environ, FARMER_OFFLINE="1"), self.assertRaisesRegex(ValueError, "live connection"):
            rehearse(self.ROW, 0.5, {})


class TestBacklogApi(WebCase):
    def test_failures_actions_and_notes_reach_the_report(self):
        self.req("/api/nope", {"a": 1})
        self.req("/api/lab/start", {"pool": "x"})
        self.req("/api/backlog/note", {"text": f"open failed {KEY}", "view": "lab"})
        self.req("/api/backlog/client", {"items": [{"msg": "x is undefined", "detail": "app.js:1"}, "bad"]})
        self.paper()
        report = self.req("/api/backlog/report")[1]["report"]
        for part in ("404 Endpoint not found", "needs a pool from a live scan", "open failed", "x is undefined",
                     "/api/tasks/create", "Dry-Run BID opened", "commit running"):
            self.assertIn(part, report)
        self.assertNotIn(KEY[:20], report)
        self.assertEqual(self.req("/api/backlog/note", {"text": "  "})[0], 400)

    def test_a_crash_in_a_read_answers_500_and_is_located(self):
        with mock.patch.object(self.runtime.journal, "summary", side_effect=RuntimeError("bad row")):
            self.assertEqual(self.req("/api/journal")[0], 500)
        issue = next(i for i in self.req("/api/backlog")[1]["issues"] if i["area"] == "/api/journal")
        self.assertIn("server.py", issue["detail"])
        self.assertTrue(any("GET /api/journal: RuntimeError: bad row" in e["msg"] for e in self.runtime.feed))

    def test_the_reason_behind_an_unknown_outcome_is_reported(self):
        self.runtime.engine.on_live_call("close_task", 90_000, {"ok": False, "error": "confirmation_unknown", "cause": "Executor timeout after 90s"})
        issue = next(i for i in self.req("/api/backlog")[1]["issues"] if i["area"] == "live.close_task")
        self.assertIn("Executor timeout after 90s", str(issue))

    def test_rehearsal_is_live_scan_only_and_hides_the_owner(self):
        pool = self.runtime.screener.last_rows[0]["pool"]
        self.assertEqual(self.req("/api/backlog/rehearse", {"pool": pool, "owner": OWNER})[0], 400)
        self.assertNotIn(OWNER, self.req("/api/backlog/report")[1]["report"])

    def test_live_call_timing_and_stalled_loops(self):
        self.runtime.engine.on_live_call("open_bid", 1500, {"ok": False, "error": "DLMM simulation failed"})
        self.assertIn("live.open_bid failed 1 of 1", self.req("/api/backlog/report")[1]["report"])
        self.runtime.backlog.step("loop.positions", 5)
        self.runtime.backlog.steps["loop.positions"]["last"] = 1
        self.runtime.code.started_at = 1
        self.runtime._threads = [object()]
        self.assertIn("positions loop", self.runtime.stalled_loops()[0])


if __name__ == "__main__":
    unittest.main()

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from farmer.core import api, node_bridge, screener
from farmer.core.engine import FarmerEngine
from farmer.core.journal import JournalStore


class SafetyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.engine = FarmerEngine(self.root, JournalStore(self.root))
        self.args = dict(pool="a", symbol="A", token_mint="m", bin_step_bps=100, base_fee_pct=2)

    def test_refuse_duplicate_mint_even_when_paused(self):
        t = self.engine.create_task(**self.args)
        self.engine.pause_task(t.task_id)
        with self.assertRaises(ValueError):
            self.engine.create_task(**{**self.args, "pool": "b"})

    def test_offline_veto(self):
        with patch("subprocess.run") as proc:
            with self.assertRaises(ValueError):
                self.engine.create_task(**self.args, dry_run=False)
            self.assertFalse(node_bridge.run_executor(["--live"])["ok"])
            proc.assert_not_called()

    def test_executor_failure_keeps_status_and_says_why(self):
        crash = MagicMock(returncode=1, stdout="", stderr="Error: 429 https://rpc.example.com/v2/SECRETPATH?api-key=SECRETKEY " + "5" * 88)
        with patch.dict("os.environ", {"FARMER_OFFLINE": "0"}), patch.object(node_bridge, "executor_ready", return_value=(True, "")), \
                patch("subprocess.run", return_value=crash):
            res = node_bridge.run_executor(["--action", "wallet"])
        self.assertEqual((res["ok"], res["error"]), (False, "confirmation_unknown"))
        self.assertIn("Executor exit 1: Error: 429 https://rpc.example.com", res["cause"])
        self.assertNotIn("SECRET", res["cause"])
        self.assertNotIn("5" * 40, res["cause"])

    def test_partial_close_is_durable_and_cannot_be_replayed(self):
        t = self.engine.create_task(**self.args)
        t.dry_run = False
        t.stop_loss_pct = -10
        def timeout(args):
            path = Path(args[args.index("--intent") + 1])
            path.write_text(json.dumps({"state": "signed", "sig": "public"}) + "\n")
            return {"ok": False, "error": "confirmation_unknown", "cause": "Executor timeout after 90s"}

        with patch("farmer.core.engine.os.getenv", side_effect=lambda name: "1" if name == "FARMER_LIVE" else None), \
                patch.object(node_bridge, "run_executor", side_effect=timeout) as execute:
            with self.assertRaises(RuntimeError):
                self.engine.close_task(t.task_id)
            restarted = FarmerEngine(self.root, JournalStore(self.root))
            self.assertEqual(restarted.get_task(t.task_id).status, "requires_attention")
            self.assertEqual(restarted.get_task(t.task_id).reconciliation[0]["sig"], "public")
            cause = restarted.get_task(t.task_id).events[0]
            self.assertEqual(cause["kind"], "CAUSE")
            self.assertIn("close_task: ValueError", cause["msg"])
            self.assertIn("executor: Executor timeout after 90s", cause["msg"])
            with self.assertRaises(ValueError):
                restarted.close_task(t.task_id)
            with self.assertRaises(KeyError):
                restarted.resume_task(t.task_id)
            execute.assert_called_once()
            self.assertEqual(restarted.journal.list_entries(), [])

    def test_missing_or_extended_mint_cannot_pass(self):
        parsed = screener.parse_meteora_pool(screener.sample_offline_pools()[0])
        for response in [None, {}, {"mint": "m", "risks": [], "tokenProgram": "unrecognized"}]:
            with patch.object(api, "http_json", return_value=response):
                row = screener.evaluate_pool(parsed, {}, rug=api.rugcheck_summary("m"))
                self.assertIsNone(row["tax_pct"])
                self.assertFalse(row["passes_gates"])
        with patch.object(api, "http_json", side_effect=TimeoutError):
            self.assertIsNone(api.rugcheck_summary("m")["tax_pct"])

    def test_price_gap_marks_resting_price_and_does_not_credit_fees(self):
        t = self.engine.create_task(**self.args)
        self.engine.step_task(t.task_id, new_active_bin_id=-30, new_price=0.7)
        self.assertEqual(t.fees_earned_sol, 0)
        self.assertLess(t.pnl_pct, -25)

    def test_prior_receipt_and_current_close_only_are_sold(self):
        task = self.engine.create_task(**self.args)
        task.dry_run = False
        task.stop_loss_pct = -10
        task.pending_token_raw = "7"
        task.pending_tok = .007

        def close(args):
            self.assertEqual(args[args.index("--carried-token-raw") + 1], "7")
            legs = []
            for sig, amount, sol in [("close", "3", "450000000"), ("swap", "-10", "50000000")]:
                legs.append(dict(state="signed", sig=sig))
                legs.append(dict(state="settled", sig=sig, leg=sig, tokenRaw=amount, solRaw=sol,
                                 rentLamports=0, feeLamports=12345))
            Path(args[args.index("--intent") + 1]).write_text("".join(json.dumps(r)+"\n" for r in legs))
            return dict(ok=True, action="close_task", closeSignatures=["close"], receivedSolRaw="450000000",
                        receivedTokenRaw="3", tokenDecimals=3, feeLamports=24690, rentLamports=0,
                        swap=dict(ok=True, sig="swap", outSol=.05))

        with patch("farmer.core.engine.os.getenv", side_effect=lambda name: "1" if name == "FARMER_LIVE" else None), \
                patch.object(node_bridge, "run_executor", side_effect=close) as execute:
            self.engine.close_task(task.task_id)
            self.engine.close_task(task.task_id)
            execute.assert_called_once()
        self.assertEqual(task.pending_tok, 0)
        self.assertEqual(task.principal_sol, .5)
        self.assertAlmostEqual(task.tx_costs_sol, .00002 + .00002469)

    def test_stop_loss_breached_close_uses_configured_slippage_and_zero_floor(self):
        task = self.engine.create_task(**self.args)
        task.dry_run = False
        task.stop_loss_pct = -10.0
        task.pnl_pct = -12.5
        seen_args = []

        def close(args):
            seen_args.extend(args)
            legs = [
                dict(state="signed", sig="c1"),
                dict(state="settled", sig="c1", leg="close", tokenRaw="100", solRaw="0", rentLamports=0, feeLamports=5000),
                dict(state="signed", sig="s1"),
                dict(state="settled", sig="s1", leg="swap", tokenRaw="-100", solRaw="430000000", rentLamports=0, feeLamports=5000),
            ]
            Path(args[args.index("--intent") + 1]).write_text("".join(json.dumps(r) + "\n" for r in legs))
            return dict(ok=True, action="close_task", closeSignatures=["c1"], receivedSolRaw="0",
                        receivedTokenRaw="100", tokenDecimals=6, feeLamports=10000, rentLamports=0,
                        swap=dict(ok=True, sig="s1", outSol=.43))

        with patch("farmer.core.engine.os.getenv", side_effect=lambda name: "1" if name == "FARMER_LIVE" else None), \
                patch.object(node_bridge, "run_executor", side_effect=close):
            closed = self.engine.close_task(task.task_id, reason="SL hit (-12.50% <= -10.0%)")
        self.assertEqual(closed.status, "CLOSED")
        self.assertEqual(float(seen_args[seen_args.index("--remaining-pct") + 1]), 3.0)
        self.assertEqual(seen_args[seen_args.index("--floor-lamports") + 1], "0")

    def test_presend_refusal_does_not_lock_task_or_pool(self):
        with patch("farmer.core.engine.os.getenv", side_effect=lambda name: "1" if name == "FARMER_LIVE" else None), \
                patch.object(api, "rugcheck_summary", return_value={"verified": True, "tax_pct": 0.0, "is_token_2022": False}), \
                patch.object(node_bridge, "run_executor", return_value={"ok": False, "preSend": True, "error": "Wallet has 0.01 SOL"}):
            with self.assertRaisesRegex(ValueError, "Wallet has 0.01 SOL"):
                self.engine.create_task(**self.args, dry_run=False, limits={"stop_loss_pct": -10.0})
        self.assertEqual(self.engine.list_tasks(include_closed=True), [])

    def test_reconcile_task_releases_attention_to_pause_or_close(self):
        t = self.engine.create_task(**self.args)
        t.status = "requires_attention"
        t.last_error = "confirmation_unknown"
        self.engine._save()
        paused = self.engine.reconcile_task(t.task_id, resolution="pause", note="Verified on Solscan")
        self.assertEqual(paused.status, "STOPPED")
        self.assertEqual(paused.last_error, "")
        t.status = "requires_attention"
        closed = self.engine.reconcile_task(t.task_id, resolution="close", note="Already closed")
        self.assertEqual(closed.status, "CLOSED")
        self.assertIn("Already closed", closed.close_reason)

    def test_rugcheck_clean_token_null_risks_passes_verified(self):
        clean_report = {
            "mint": "m",
            "risks": None,
            "tokenProgram": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
            "score": 10,
        }
        with patch.object(api, "http_json", return_value=clean_report):
            res = api.rugcheck_summary("m")
        self.assertTrue(res["verified"])
        self.assertEqual(res["tax_pct"], 0.0)
        self.assertFalse(res["is_token_2022"])

    def test_small_clock_skew_does_not_fail_freshness(self):
        from farmer.core.math1bin import microstructure
        pool = dict(pool="p", token_mint="m", base_fee_pct=2, bin_step_bps=100,
                    observed_sol_usd=100, vol_1h_usd=20000, observed_at=100)
        dex = dict(pool_flow={"p": dict(buys=10, sells=10, volume=4000)},
                   agg_vol_5m=5000, price_usd=1, observed_at=100)
        chain = dict(ok=True, pool="p", tokenMint="m", binStep=100, activePrice=.01,
                     baseFeePct=2, effectiveFeePct=2.2, protocolFeePct=5, observedAt=101.2, slot=22,
                     bins=[dict(offset=-i, binId=-i, totalSolEq=d, solAmt=1) for i, d in enumerate([2, 3, 5, 10])])
        r = microstructure(pool, dex, chain, {}, .5, now=100.0)
        self.assertNotIn("Stale or missing timestamps", r["refusal_reasons"])
        self.assertNotIn("Size uneconomic or cost inputs missing", r["refusal_reasons"])

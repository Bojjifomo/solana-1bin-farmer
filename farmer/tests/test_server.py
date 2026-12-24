"""HTTP integration tests for Solana 1-Bin Farmer web server (offline-safe)."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.request
import urllib.error
from pathlib import Path

from farmer.web.server import create_server


class TestWebServer(unittest.TestCase):
    def setUp(self):
        os.environ["FARMER_OFFLINE"] = "1"
        self.tmp = tempfile.TemporaryDirectory()
        self.server, self.runtime = create_server("127.0.0.1", 0, Path(self.tmp.name), start_daemon=False)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.runtime.stop()
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, path: str, method: str = "GET", payload: dict | None = None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json"} if data is not None else {},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_offline_live_veto_and_additive_fields(self):
        _, status = self._req("/api/status")
        self.assertFalse(status["live_enabled"])
        _, settings = self._req("/api/settings")
        self.assertIs(settings["settings"]["farmer"]["default_dry_run"], True)
        _, result = self._req("/api/screener")
        row = result["pools"][0]
        for field in ("effective_fee_pct", "support_wall_ratio", "air_pocket_risk", "bin0_sol_share_pct",
                      "flow_symmetry", "route_share", "data_age_sec", "modeled_net_ev_hr_pct"):
            self.assertIn(field, row)
            self.assertIsNone(row[field])
        with self.assertRaises(urllib.error.HTTPError) as refused:
            self._req("/api/tasks/create", "POST", {"pool": row["pool"], "dry_run": False})
        self.assertEqual(refused.exception.code, 400)
        self.assertFalse(self.runtime.engine.tasks)
        _, log = self._req("/api/feed")
        self.assertTrue(any(e["kind"] == "ERROR" and "POST /api/tasks/create: ValueError" in e["msg"] for e in log["feed"]))
        _, report = self._req("/api/backtest", "POST", {"mode": "tape", "events": [row]})
        self.assertEqual(report["status"], "unscorable")

    def test_reconciliation_is_visible_and_blocks_actions(self):
        _, data = self._req("/api/tasks/create", "POST", {"pool": "test"})
        task = self.runtime.engine.get_task(data["task"]["task_id"])
        task.status = "requires_attention"
        _, status = self._req("/api/status")
        self.assertIn(task.task_id, status["requires_attention"])
        for action in ("resume", "simulate", "close"):
            with self.assertRaises(urllib.error.HTTPError) as refused:
                self._req(f"/api/tasks/{task.task_id}/{action}", "POST", {})
            self.assertEqual(refused.exception.code, 400)
        self.assertEqual(task.status, "requires_attention")

    def test_full_api_workflow(self):
        code, st = self._req("/api/status")
        self.assertEqual(code, 200)
        self.assertTrue(st["ok"])

        code, sc = self._req("/api/screener")
        self.assertEqual(code, 200)
        self.assertGreaterEqual(len(sc["pools"]), 5)
        top = sc["pools"][0]

        # Create Dry-Run 1-bin task
        code, created = self._req(
            "/api/tasks/create",
            method="POST",
            payload={"pool": top["pool"], "bins": 1, "start_sol": 0.5, "dry_run": True},
        )
        self.assertEqual(code, 201)
        tid = created["task"]["task_id"]

        # Simulate 2 ping-pong flips (BID -> ASK -> BID)
        _, sim1 = self._req(f"/api/tasks/{tid}/simulate", method="POST", payload={"direction": "pingpong"})
        self.assertEqual(sim1["action"], "rebalanced_to_ask")
        _, sim2 = self._req(f"/api/tasks/{tid}/simulate", method="POST", payload={"direction": "pingpong"})
        self.assertEqual(sim2["action"], "rebalanced_to_bid")
        self.assertEqual(sim2["task"]["fees_earned_sol"], 0)

        # Close task and verify journal
        _, closed = self._req(f"/api/tasks/{tid}/close", method="POST", payload={"reason": "API test"})
        self.assertEqual(closed["task"]["status"], "CLOSED")

        _, jn = self._req("/api/journal")
        self.assertEqual(jn["summary"]["total_tasks"], 1)

    def test_reconcile_endpoint_releases_attention(self):
        _, sc = self._req("/api/screener")
        top = sc["pools"][0]
        _, created = self._req(
            "/api/tasks/create",
            method="POST",
            payload={"pool": top["pool"], "bins": 1, "start_sol": 0.5, "dry_run": True},
        )
        tid = created["task"]["task_id"]
        task = self.runtime.engine.get_task(tid)
        task.status = "requires_attention"
        task.last_error = "confirmation_unknown"
        self.runtime.engine._save()

        code, res = self._req(
            f"/api/tasks/{tid}/reconcile",
            method="POST",
            payload={"resolution": "pause", "note": "Verified on Solscan"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(res["task"]["status"], "STOPPED")
        self.assertEqual(res["task"]["last_error"], "")


if __name__ == "__main__":
    unittest.main()

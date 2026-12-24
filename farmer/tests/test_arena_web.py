"""HTTP contract for security, settings, depth, tasks and the arena (offline, temp data)."""
from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from farmer.core import engine as engine_module
from farmer.core.recorder import TapeRecorder
from farmer.core.settings import SettingsStore
from farmer.tests.test_paper_sim import obs
from farmer.web import server as server_module
from farmer.web.server import allowed_networks, client_allowed, create_server, host_allowed, same_origin


class WebCase(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, FARMER_OFFLINE="1")
        env.start()
        self.addCleanup(env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.server, self.runtime = create_server("127.0.0.1", 0, self.dir, start_daemon=False)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def req(self, path, payload=None, method=None, raw=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        body = raw if raw is not None else json.dumps(payload).encode() if payload is not None else None
        conn.request(method or ("GET" if body is None else "POST"), path, body, headers or {})
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response.status, json.loads(data)

    def paper(self, index=0, **kw):
        row = self.runtime.screener.last_rows[index]
        code, data = self.req("/api/tasks/create", {"pool": row["pool"], **kw})
        self.assertEqual(code, 201 if data["ok"] else 400)
        return data


class TestAccess(WebCase):
    def test_dns_rebinding_and_cross_origin_are_refused(self):
        evil = {"Host": f"evil.example:{self.port}"}
        for path, payload in (("/api/settings", None), ("/", None), ("/api/settings", {"auto_spawn": {"enabled": True}})):
            self.assertEqual(self.req(path, payload, headers=evil)[0], 403)
        same = f"http://127.0.0.1:{self.port}"
        for headers in ({"Origin": "null"}, {"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"},
                        {"Origin": "file://"}, {"Origin": same, "Sec-Fetch-Site": "same-site"},
                        {"Origin": "http://127.0.0.1:1"}):
            self.assertEqual(self.req("/api/arena/stop", {}, headers=headers)[0], 403, headers)
        self.assertEqual(self.req("/api/arena/stop", {}, headers={"Origin": same})[0], 200)
        self.assertEqual(self.req("/api/arena/stop", {})[0], 200)

    def test_host_rules(self):
        for good in ("127.0.0.1:8877", "localhost", "[::1]:8877", "100.80.1.2:8877", "mini.tail1234.ts.net", "Mini.local:8877"):
            self.assertTrue(host_allowed(good), good)
        for bad in (None, "", "evil.com", "127.0.0.1.evil.com", "localhost.evil.com", "a@localhost", "x.ts.net.evil.com",
                    "localhost/evil", "localhost:notaport"):
            self.assertFalse(host_allowed(bad), bad)
        with mock.patch.dict(os.environ, FARMER_ALLOWED_HOSTS="farm.lan"):
            self.assertTrue(host_allowed("farm.lan:8877"))
        self.assertTrue(same_origin("https://mini.ts.net", "mini.ts.net", "same-origin"))

    def test_client_networks(self):
        nets = allowed_networks()
        for good in ("127.0.0.1", "::1", "100.64.0.1", "100.127.255.254", "::ffff:127.0.0.1", "fd7a:115c:a1e0::5"):
            self.assertTrue(client_allowed(good, nets), good)
        for bad in ("192.168.1.9", "10.0.0.2", "100.128.0.1", "8.8.8.8", "junk"):
            self.assertFalse(client_allowed(bad, nets), bad)
        with mock.patch.dict(os.environ, FARMER_ALLOWED_CLIENTS="192.168.1.0/24"):
            self.assertTrue(client_allowed("192.168.1.9", allowed_networks()))
        with mock.patch.dict(os.environ, FARMER_ALLOWED_CLIENTS="everyone"), self.assertRaises(RuntimeError):
            allowed_networks()

    def test_malformed_bodies_change_nothing(self):
        task = self.paper()["task"]
        for raw in (b"{", b"[]", b"null", b'"x"', b'{"a": NaN}', b'{"a": Infinity}', b"\xff\xfe", b"[" * 100_000):
            self.assertEqual(self.req(f"/api/tasks/{task['task_id']}/close", raw=raw)[0], 400, raw[:12])
        self.assertEqual(self.runtime.engine.get_task(task["task_id"]).status, "RUNNING")
        self.assertEqual(self.req("/api/settings", method="POST", headers={"Content-Length": "2000000"})[0], 413)
        self.assertEqual(self.req("/api/settings", method="POST", headers={"Content-Length": "-1"})[0], 400)
        self.assertEqual(self.req(f"/api/tasks/{task['task_id']}/pause", method="POST")[0], 200)

    def test_static_server_exposes_only_web_assets(self):
        for path in ("/server.py", "/../../config.json", "/%2e%2e/server.py"):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            conn.request("GET", path)
            self.assertNotIn(b"import", conn.getresponse().read()[:2000])
            conn.close()


class TestSettings(WebCase):
    def test_corrupt_overlay_fails_closed_until_reset(self):
        self.req("/api/settings", {"farmer": {"default_start_sol": 0.7}})
        self.runtime.settings.overlay_path.write_text('{"auto_spawn": {"enabled": tr')
        code, data = self.req("/api/settings")
        self.assertEqual(code, 200)
        self.assertIn("corrupt", data["error"])
        self.assertIs(data["settings"]["auto_spawn"]["enabled"], False)
        self.assertEqual(data["settings"]["farmer"]["default_start_sol"], 0.7)
        self.assertEqual(self.req("/api/settings", {"farmer": {"default_start_sol": 1}})[0], 400)
        with self.assertRaisesRegex(ValueError, "blocked"):
            self.runtime._refuse_unsafe_settings()
        self.assertEqual(self.req("/api/settings/reset", {})[0], 200)
        self.assertIsNone(self.req("/api/settings")[1]["error"])
        self.assertTrue(list(self.dir.glob("settings.corrupt-*.json")))

    def test_bad_updates_are_refused(self):
        for patch in ({"farmer": 5}, {"farmer": {"default_start_sol": "lots"}}, {"auto_spawn": {"dry_run": "no"}},
                      {"farmer": {"default_limits": {"stop_loss_pct": 10}}}, {"arena": []}):
            self.assertEqual(self.req("/api/settings", patch)[0], 400, patch)
        self.assertFalse(self.runtime.settings.overlay_path.exists())

    def test_old_settings_files_still_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "settings.json").write_text(json.dumps({"farmer": {"default_bins": 2}, "legacy": {"x": 1}}))
            cfg = SettingsStore(Path(tmp)).load()
            self.assertEqual((cfg["farmer"]["default_bins"], cfg["legacy"]["x"]), (2, 1))
            self.assertIs(cfg["farmer"]["default_dry_run"], True)
            self.assertIs(cfg["arena"]["enabled"], False)

    def test_concurrent_updates_are_not_lost(self):
        threads = [threading.Thread(target=self.runtime.settings.update, args=({f"k{i}": i},)) for i in range(12)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(1 for k in self.runtime.settings.overlay() if k.startswith("k")), 12)
        self.assertFalse(list(self.dir.glob("*.tmp")))


class TestTasks(WebCase):
    def test_tasks_never_wait_for_the_engine(self):
        self.paper()
        entered, release = threading.Event(), threading.Event()

        def hold():
            with self.runtime.engine._lock:
                entered.set()
                release.wait(5)

        holder = threading.Thread(target=hold)
        holder.start()
        entered.wait()
        try:
            started = time.monotonic()
            for path in ("/api/tasks", "/api/status"):
                code, _ = self.req(path)
                self.assertEqual(code, 200)
            self.assertEqual(len(self.req("/api/tasks")[1]["tasks"]), 1)
            self.assertLess(time.monotonic() - started, 0.5)
        finally:
            release.set()
            holder.join()

    def test_in_flight_transaction_is_not_reported_as_a_fault(self):
        engine = self.runtime.engine
        task = engine.get_task(self.paper()["task"]["task_id"])
        task.status = "requires_attention"
        engine._publish(in_flight=task, previous="RUNNING")
        row = engine._snapshot[0]
        self.assertEqual((row["status"], row["in_flight"]), ("RUNNING", True))
        self.assertEqual(engine.task_snapshot()[0]["status"], "requires_attention")

    def test_telegram_is_sent_outside_the_lock(self):
        engine, started, release = self.runtime.engine, threading.Event(), threading.Event()

        def slow(_):
            started.set()
            release.wait(5)

        with mock.patch.object(engine_module.notify, "is_configured", return_value=True), \
                mock.patch.object(engine_module.notify, "send_telegram", side_effect=slow), \
                mock.patch.dict(os.environ, FARMER_OFFLINE="0"):
            engine._notify("hello")
            self.assertTrue(started.wait(2))
            self.assertTrue(engine._lock.acquire(timeout=0.2))
            engine._lock.release()
            release.set()

    def test_non_finite_limits_never_reach_state(self):
        tid = self.paper()["task"]["task_id"]
        for bad in ("NaN", "inf", "abc", 5, -100, True):
            self.assertEqual(self.req(f"/api/tasks/{tid}/limits", {"stop_loss_pct": bad})[0], 400, bad)
        self.assertEqual(self.runtime.engine.get_task(tid).stop_loss_pct, -10.0)
        self.assertFalse(self.paper(limits={"take_profit_pct": "nan"})["ok"])
        self.assertEqual(len(self.runtime.engine.tasks), 1)

    def test_live_task_keeps_its_stop_loss(self):
        task = self.runtime.engine.get_task(self.paper()["task"]["task_id"])
        task.dry_run = False
        with self.assertRaisesRegex(ValueError, "stop loss"):
            self.runtime.engine.update_limits(task.task_id, {"stop_loss_pct": None})

    def test_client_usd_price_cannot_poison_paper_pnl(self):
        engine = self.runtime.engine
        task = engine.get_task(self.paper(entry_price=150.0)["task"]["task_id"])
        self.assertLess(task.entry_price, 1.0)
        price = task.entry_price
        self.assertEqual(engine.observe_price(task.task_id, price, 1.0)["action"], "anchored")
        engine.observe_price(task.task_id, price, 2.0)
        self.assertEqual((task.status, task.pnl_pct > -0.1), ("RUNNING", True))

    def test_paper_crossing_needs_depth_and_waits_for_landing(self):
        engine = self.runtime.engine
        task = engine.get_task(self.paper(rebalance_delay_sec=0, limits={"stop_loss_pct": -90})["task"]["task_id"])
        price, step = 0.001, 1 + task.bin_step_bps / 10_000
        engine.observe_price(task.task_id, price, 0.0)
        engine.observe_price(task.task_id, price / step, 1.0)
        self.assertEqual(task.principal_tok, 0)  # Touch only.
        engine.observe_price(task.task_id, price / step**2, 2.0)
        self.assertGreater(task.principal_tok, 0)
        self.assertEqual(task.fees_earned_sol, 0)  # No verified depth.
        engine.observe_price(task.task_id, price / step**2, 5.0)
        self.assertEqual(task.side, "BID_SOL")
        engine.observe_price(task.task_id, price / step**2, 20.0)
        self.assertEqual(task.side, "ASK_TOKEN")
        now = time.time()
        engine.set_market({task.pool: obs(now - 1_800_000_000, 0, pool=task.pool, effective_fee_pct=4.0)})
        engine.observe_price(task.task_id, price * step, 21.0)
        self.assertGreater(task.fees_earned_sol, 0)
        engine.set_market({})
        held = task.principal_tok
        engine.close_task(task.task_id)
        self.assertEqual(task.exit_cost_sol > 0, held > 0)

    def test_simulated_tasks_are_marked(self):
        tid = self.paper()["task"]["task_id"]
        self.req(f"/api/tasks/{tid}/simulate", {"scenario": "pingpong"})
        self.req(f"/api/tasks/{tid}/close", {})
        self.assertIs(self.runtime.journal.list_entries()[0]["simulated"], True)

    def test_live_positions_poll_first_and_one_failure_is_isolated(self):
        self.paper()
        live = self.runtime.engine.get_task(self.paper(1)["task"]["task_id"])
        live.dry_run = False
        order = []
        with mock.patch.dict(os.environ, FARMER_OFFLINE="0"), \
                mock.patch.object(server_module.node_bridge, "run_executor",
                                  side_effect=lambda *a, **k: order.append("live") or {"ok": False}), \
                mock.patch.object(server_module.api, "get_pool", side_effect=lambda *a: order.append("paper") or 1 / 0):
            self.runtime.poll_active_tasks()
        self.assertEqual(order[-1], "paper")
        self.assertIn("ZeroDivisionError", self.runtime.loop_errors["positions"]["error"])


class TestDepth(WebCase):
    def test_depth_is_cached_and_single_flight(self):
        calls = []

        def inspect(pool, radius):
            calls.append(radius)
            time.sleep(0.1)
            return {"ok": True, "solIsX": True, "activeBinId": 10, "binStep": 100, "effectiveFeePct": 3,
                    "bins": [{"binId": i, "solAmt": float(i > 10), "totalSolEq": 1.0} for i in range(2, 19)]}

        from farmer.core import ta
        with mock.patch.dict(os.environ, FARMER_OFFLINE="0"), \
                mock.patch.object(server_module.node_bridge, "executor_ready", return_value=(True, "")), \
                mock.patch.object(server_module.node_bridge, "inspect_active_bin", side_effect=inspect), \
                mock.patch.object(ta, "analyze_pool", return_value={"ta_signal": "NEUTRAL"}):
            threads = [threading.Thread(target=self.req, args=("/api/pool/PoolAbc/depth",)) for _ in range(5)]
            [t.start() for t in threads]
            [t.join() for t in threads]
            _, data = self.req("/api/pool/PoolAbc/depth")
        self.assertEqual(calls, [8])
        self.assertTrue(data["cached"])
        self.assertEqual([len(data["view"]), data["view"][0]["offset"]], [17, -8])
        self.assertEqual(data["view"][0]["sol"], 1.0)  # Negative offsets are the SOL side after the flip.

    def test_bad_ids_and_estimates(self):
        for bad in ("a%20b", "a.b", "x" * 65, "a%2Fb"):
            self.assertEqual(self.req(f"/api/pool/{bad}/depth")[0], 400, bad)
        _, data = self.req(f"/api/pool/{self.runtime.screener.last_rows[0]['pool']}/depth")
        self.assertEqual((data["source"], data["onchain_verified"], data["history"]), ("estimated", False, []))

    def test_candles_are_priced_in_sol_cached_and_quiet_offline(self):
        pool = self.runtime.screener.last_rows[0]
        self.assertEqual(self.req("/api/pool/a.b/candles")[0], 400)
        self.assertEqual(self.req(f"/api/pool/{pool['pool']}/candles")[1]["candles"], [])
        rows = [{"timestamp": 600, "open": 4, "high": 5, "low": 2, "close": 2.5},
                {"timestamp": 300, "open": 2, "high": 4, "low": 1, "close": 4},
                {"timestamp": 900, "open": 0, "high": 1, "low": 0, "close": 1}, {"timestamp": 1200}]
        with mock.patch.dict(os.environ, FARMER_OFFLINE="0"), \
                mock.patch.object(server_module.api, "get_ohlcv", return_value=rows) as fetch, \
                mock.patch.dict(pool, sol_is_x=True):
            _, data = self.req(f"/api/pool/{pool['pool']}/candles")
            self.req(f"/api/pool/{pool['pool']}/candles")
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(data["candles"], [  # Oldest first, flipped, broken bars dropped.
            {"time": 300, "open": 0.5, "high": 1.0, "low": 0.25, "close": 0.25},
            {"time": 600, "open": 0.25, "high": 0.5, "low": 0.2, "close": 0.4}])


class TestArenaApi(WebCase):
    def test_arena_stays_out_of_tasks_and_is_offline_safe(self):
        code, data = self.req("/api/arena")
        self.assertEqual((code, data["enabled"], len(data["presets"])), (200, False, 4))
        self.assertEqual(data["presets"][0]["verdict"]["status"], "NOT_ENOUGH_DATA")
        self.assertEqual(self.req("/api/arena/start", {})[0], 400)
        self.assertEqual(self.req("/api/tasks")[1]["tasks"], [])

    def test_start_and_stop_persist_without_touching_live_flags(self):
        with mock.patch.dict(os.environ, FARMER_OFFLINE="0"):
            self.assertEqual(self.req("/api/arena/start", {})[1]["enabled"], True)
        self.assertEqual(self.runtime.settings.overlay(), {"arena": {"enabled": True}})
        self.assertEqual(self.req("/api/arena/stop", {})[1]["enabled"], False)

    def test_lock_prefills_but_never_enables_live(self):
        body = {"strategy_id": "Cv1", "confirm": True}
        self.assertEqual(self.req("/api/strategy/lock", body)[0], 400)
        self.assertEqual(self.req("/api/strategy/lock", {**body, "confirm": "yes", "override_reason": "x" * 20})[0], 400)
        code, data = self.req("/api/strategy/lock", {**body, "override_reason": "Testing the lock flow"})
        self.assertEqual(code, 201)
        cfg = self.runtime.settings.load()
        self.assertIs(cfg["farmer"]["default_dry_run"], True)
        self.assertIs(cfg["auto_spawn"]["enabled"], False)
        self.assertFalse(self.runtime.engine.tasks)
        strategy = self.req("/api/arena")[1]["strategy"]
        self.assertEqual(strategy["current"]["strategy_id"], "Cv1")
        self.assertTrue(all(strategy["entry_blocks"].values()))  # Offline rows have no verified wall.
        task = self.paper(strategy_id="Cv1", crowding_drop_pct=35, max_hold_hours=2)["task"]
        self.assertEqual((task["strategy_id"], task["crowding_drop_pct"], task["dry_run"]), ("Cv1", 35.0, True))
        self.assertFalse(self.paper(strategy_id="Av1")["ok"])
        self.assertEqual(self.req("/api/strategy/unlock", {})[0], 400)
        self.assertEqual(self.req("/api/strategy/unlock", {"confirm": True})[0], 200)

    def test_only_the_control_preset_is_editable(self):
        self.assertEqual(self.req("/api/arena/preset", {"id": "A", "params": {"bins": 2}})[0], 400)
        self.assertEqual(self.req("/api/arena/preset", {"id": "D", "params": {"bins": 2}})[1]["preset"]["strategy_id"], "Dv2")

    def test_stress_endpoint_answers_200(self):
        code, data = self.req("/api/backtest", {"mode": "stress"})
        self.assertEqual((code, data["ok"]), (200, True))


class TestRecorder(unittest.TestCase):
    def test_retention_is_bounded_and_keeps_today(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorder = TapeRecorder(Path(tmp))
            recorder.directory.mkdir(parents=True, exist_ok=True)
            today = datetime.now(timezone.utc).date().isoformat()
            for name in ("2020-01-01", "2020-01-02", "2020-01-03", today):
                (recorder.directory / f"{name}.jsonl").write_bytes(b"x" * 600_000)
            (recorder.directory / "notes.txt").write_text("keep")
            recorder._prune({"max_mb": 1.5, "retention_days": 14}, today)
            self.assertEqual({p.name for p in recorder.directory.iterdir()},
                             {f"{today}.jsonl", "2020-01-03.jsonl", "notes.txt"})
            recorder._prune({"max_mb": 1, "retention_days": 1}, today)
            self.assertFalse(recorder.capped)
            (recorder.directory / f"{today}.jsonl").write_bytes(b"x" * 1_100_000)
            recorder._prune({"max_mb": 1, "retention_days": 1}, today)
            self.assertTrue(recorder.capped)
            self.assertTrue((recorder.directory / f"{today}.jsonl").exists())


if __name__ == "__main__":
    unittest.main()

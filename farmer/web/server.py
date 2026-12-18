"""Stdlib ThreadingHTTPServer + background screener/farmer daemon (port 8877)."""
from __future__ import annotations

import json
import mimetypes
import os
import random
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .. import __version__
from ..core import api, node_bridge, notify
from ..core.engine import FarmerEngine
from ..core.journal import JournalStore
from ..core.screener import ActiveBinScreener
from ..core.settings import SettingsStore

WEB_DIR = Path(__file__).resolve().parent


class AppRuntime:
    def __init__(self, data_dir: Path, start_daemon: bool = True):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings = SettingsStore(self.data_dir)
        self.journal = JournalStore(self.data_dir)
        self.engine = FarmerEngine(self.data_dir, self.journal)
        self.screener = ActiveBinScreener()
        self._stop_evt = threading.Event()
        self._daemon_thread: threading.Thread | None = None

        # Initial scan so the first page load has immediate data
        self.scan_now(inspect_onchain=False)
        if start_daemon:
            self._daemon_thread = threading.Thread(target=self._loop, daemon=True, name="farmer-daemon")
            self._daemon_thread.start()

    def stop(self) -> None:
        self._stop_evt.set()

    def scan_now(self, inspect_onchain: bool = False) -> dict[str, Any]:
        cfg = self.settings.load()
        result = self.screener.scan(cfg, inspect_onchain=inspect_onchain)

        # Dispatch Telegram sniper alerts for high-conviction setups
        for row in self.screener.due_alerts(cfg):
            notify.send_telegram(notify.format_opportunity_alert(row))

        # Optional Auto-Spawn guardrailed execution
        acfg = cfg.get("auto_spawn") or {}
        if acfg.get("enabled"):
            min_score = float(acfg.get("min_score") or 72)
            for row in result.get("pools", []):
                if not row.get("passes_gates") or float(row.get("score") or 0) < min_score:
                    continue
                ok, _ = self.engine.can_auto_spawn(row["pool"], row["token_mint"], cfg)
                if ok:
                    try:
                        self.engine.create_task(
                            pool=row["pool"],
                            symbol=row["symbol"],
                            token_mint=row["token_mint"],
                            bin_step_bps=int(row["bin_step_bps"]),
                            base_fee_pct=float(row["base_fee_pct"]),
                            bins=int(acfg.get("bins") or 1),
                            start_sol=float(acfg.get("start_sol") or 0.25),
                            dry_run=bool(acfg.get("dry_run", True)),
                            entry_price=float(row.get("token_price_usd") or 1.0),
                            active_bin_id=int(row.get("active_bin_id") or 0),
                            limits=(cfg.get("farmer") or {}).get("default_limits"),
                            rebalance_delay_sec=int((cfg.get("farmer") or {}).get("rebalance_delay_sec", 8)),
                            min_oos_bins=int((cfg.get("farmer") or {}).get("min_oos_bins", 1)),
                            max_consecutive_down_flips=int((cfg.get("farmer") or {}).get("max_consecutive_down_flips", 6)),
                            cfg=cfg,
                        )
                    except Exception:
                        pass
        return result

    def poll_active_tasks(self) -> None:
        cfg = self.settings.load()
        offline = os.environ.get("FARMER_OFFLINE") == "1"
        for row in self.engine.list_tasks(include_closed=False):
            if row["status"] != "RUNNING":
                continue
            tid = row["task_id"]
            if row["dry_run"]:
                # In live-network dry-run, try reading live Meteora price; in offline mode leave manual/sim step
                if not offline:
                    try:
                        p = api.get_pool(row["pool"])
                        cur_price = float(p.get("current_price") or row["current_price"])
                        if cur_price > 0 and row["current_price"] > 0:
                            step = row["bin_step_bps"] / 10_000.0
                            delta_bins = int(round((cur_price - row["current_price"]) / max(row["current_price"] * step, 1e-12)))
                            self.engine.step_task(
                                tid,
                                new_active_bin_id=row["active_bin_id"] + delta_bins,
                                new_price=cur_price,
                                cfg=cfg,
                            )
                    except Exception:
                        pass
                continue

            # Live position: read on-chain active bin + position state
            if not offline and row.get("position_pubkey"):
                st = node_bridge.run_executor(
                    [
                        "--action",
                        "inspect_active_bin",
                        "--pool",
                        row["pool"],
                        "--radius",
                        "1",
                    ],
                    timeout=20,
                )
                if st.get("ok"):
                    self.engine.step_task(
                        tid,
                        new_active_bin_id=int(st.get("activeBinId") or row["active_bin_id"]),
                        new_price=float(st.get("activePrice") or row["current_price"]),
                        cfg=cfg,
                    )

    def _loop(self) -> None:
        last_scan = time.time()
        while not self._stop_evt.is_set():
            cfg = self.settings.load()
            poll_sec = max(2, int((cfg.get("farmer") or {}).get("poll_interval_sec", 4)))
            scan_sec = max(15, int((cfg.get("screener") or {}).get("scan_interval_sec", 45)))
            try:
                self.poll_active_tasks()
                if time.time() - last_scan >= scan_sec:
                    self.scan_now(inspect_onchain=False)
                    last_scan = time.time()
            except Exception:
                pass
            self._stop_evt.wait(poll_sec)


def make_handler(runtime: AppRuntime):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_text(self, text: str, content_type: str = "text/plain; charset=utf-8", status: int = 200) -> None:
            body = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 1_000_000))
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except json.JSONDecodeError:
                return {}

        def _serve_static(self, rel: str) -> None:
            rel = "index.html" if rel in ("", "/") else rel.lstrip("/")
            target = (WEB_DIR / rel).resolve()
            if not str(target).startswith(str(WEB_DIR.resolve())) or not target.is_file():
                self._send_json({"ok": False, "error": "Not found"}, 404)
                return
            mime, _ = mimetypes.guess_type(str(target))
            data = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/api/status":
                exec_ok, exec_msg = node_bridge.executor_ready()
                w = node_bridge.wallet_status() if exec_ok else {"configured": False, "pubkey": None, "balanceSol": 0.0}
                tasks = runtime.engine.list_tasks(include_closed=False)
                self._send_json(
                    {
                        "ok": True,
                        "version": __version__,
                        "offline": os.environ.get("FARMER_OFFLINE") == "1",
                        "executor_ready": exec_ok,
                        "executor_msg": exec_msg,
                        "wallet": w,
                        "telegram_configured": notify.is_configured(),
                        "active_tasks": len(tasks),
                        "running_tasks": sum(1 for t in tasks if t["status"] == "RUNNING"),
                        "regime": runtime.screener.last_regime,
                        "scanned_at": runtime.screener.last_scan_at,
                        "source": runtime.screener.source,
                    }
                )
                return

            if path == "/api/screener":
                self._send_json(
                    {
                        "ok": True,
                        "scanned_at": runtime.screener.last_scan_at,
                        "source": runtime.screener.source,
                        "error": runtime.screener.last_error,
                        "regime": runtime.screener.last_regime,
                        "pools": runtime.screener.last_rows,
                    }
                )
                return

            if path == "/api/tasks":
                include_closed = qs.get("all", ["0"])[0] == "1"
                self._send_json({"ok": True, "tasks": runtime.engine.list_tasks(include_closed=include_closed)})
                return

            if path == "/api/journal":
                self._send_json(
                    {
                        "ok": True,
                        "summary": runtime.journal.summary(),
                        "entries": runtime.journal.list_entries(limit=100),
                    }
                )
                return

            if path == "/api/journal.csv":
                self._send_text(runtime.journal.to_csv(), "text/csv; charset=utf-8")
                return

            if path == "/api/settings":
                self._send_json({"ok": True, "settings": runtime.settings.load()})
                return

            self._serve_static(path)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            body = self._read_json()

            try:
                if path == "/api/screener/scan":
                    res = runtime.scan_now(inspect_onchain=bool(body.get("inspect_onchain", False)))
                    self._send_json({"ok": True, **res})
                    return

                if path == "/api/tasks/create":
                    cfg = runtime.settings.load()
                    fcfg = cfg.get("farmer") or {}
                    pool = str(body.get("pool") or "").strip()
                    if not pool:
                        self._send_json({"ok": False, "error": "pool address is required"}, 400)
                        return
                    # Lookup metadata from screener if omitted
                    matched = next((r for r in runtime.screener.last_rows if r["pool"] == pool), {})
                    task = runtime.engine.create_task(
                        pool=pool,
                        symbol=str(body.get("symbol") or matched.get("symbol") or "TOKEN"),
                        token_mint=str(body.get("token_mint") or matched.get("token_mint") or ""),
                        bin_step_bps=int(body.get("bin_step_bps") or matched.get("bin_step_bps") or 100),
                        base_fee_pct=float(body.get("base_fee_pct") or matched.get("base_fee_pct") or 2.0),
                        bins=int(body.get("bins") or fcfg.get("default_bins", 1)),
                        start_sol=float(body.get("start_sol") or fcfg.get("default_start_sol", 0.5)),
                        dry_run=bool(body.get("dry_run", fcfg.get("default_dry_run", True))),
                        entry_price=float(body.get("entry_price") or matched.get("token_price_usd") or 1.0),
                        active_bin_id=int(body.get("active_bin_id") or matched.get("active_bin_id") or 0),
                        limits=body.get("limits") or fcfg.get("default_limits"),
                        rebalance_delay_sec=int(body.get("rebalance_delay_sec", fcfg.get("rebalance_delay_sec", 8))),
                        min_oos_bins=int(body.get("min_oos_bins", fcfg.get("min_oos_bins", 1))),
                        max_consecutive_down_flips=int(
                            body.get("max_consecutive_down_flips", fcfg.get("max_consecutive_down_flips", 6))
                        ),
                        cfg=cfg,
                    )
                    self._send_json({"ok": True, "task": task.to_dict()}, 201)
                    return

                if path == "/api/settings":
                    updated = runtime.settings.update(body)
                    self._send_json({"ok": True, "settings": updated})
                    return

                if path == "/api/settings/reset":
                    updated = runtime.settings.reset()
                    self._send_json({"ok": True, "settings": updated})
                    return

                # Task-specific endpoints: /api/tasks/<id>/<action>
                parts = [p for p in path.split("/") if p]
                if len(parts) == 4 and parts[0] == "api" and parts[1] == "tasks":
                    tid, action = parts[2], parts[3]
                    cfg = runtime.settings.load()
                    if action == "pause":
                        t = runtime.engine.pause_task(tid)
                        self._send_json({"ok": True, "task": t.to_dict()})
                        return
                    if action == "resume":
                        t = runtime.engine.resume_task(tid)
                        self._send_json({"ok": True, "task": t.to_dict()})
                        return
                    if action == "topup":
                        t = runtime.engine.topup_sol(tid, float(body.get("amount_sol") or 0))
                        self._send_json({"ok": True, "task": t.to_dict()})
                        return
                    if action == "limits":
                        t = runtime.engine.update_limits(tid, body)
                        self._send_json({"ok": True, "task": t.to_dict()})
                        return
                    if action == "simulate":
                        # Deterministic 1-cycle ping-pong step for Paper / Dry-Run testing
                        task = runtime.engine.get_task(tid)
                        if not task:
                            self._send_json({"ok": False, "error": "Task not found"}, 404)
                            return
                        direction = str(body.get("direction") or "pingpong")
                        step_frac = task.bin_step_bps / 10_000.0
                        now_ts = time.time() + task.rebalance_delay_sec + 1
                        if direction == "down":
                            nxt_bin = task.lower_bin_id - 1
                            nxt_price = task.current_price * (1.0 - step_frac * (task.bins + 0.5))
                        elif direction == "up":
                            nxt_bin = task.upper_bin_id + 1
                            nxt_price = task.current_price * (1.0 + step_frac * (task.bins + 0.5))
                        else:
                            # Cross the current active side to trigger a full zero-swap fee-stacking flip
                            if task.side == "BID_SOL":
                                nxt_bin = task.lower_bin_id
                                nxt_price = task.current_price * (1.0 - step_frac * task.bins)
                            else:
                                nxt_bin = task.upper_bin_id
                                nxt_price = task.current_price * (1.0 + step_frac * task.bins)
                        # First tick sets oor_since, second tick confirms after delay
                        runtime.engine.step_task(tid, new_active_bin_id=nxt_bin, new_price=nxt_price, now_ts=time.time(), cfg=cfg)
                        res = runtime.engine.step_task(tid, new_active_bin_id=nxt_bin, new_price=nxt_price, now_ts=now_ts, cfg=cfg)
                        self._send_json({"ok": True, **res})
                        return
                    if action == "close":
                        t = runtime.engine.close_task(
                            tid,
                            reason=str(body.get("reason") or "Manual close"),
                            sell_to_sol=body.get("sell_to_sol"),
                            cfg=cfg,
                        )
                        self._send_json({"ok": True, "task": t.to_dict()})
                        return

                self._send_json({"ok": False, "error": "Endpoint not found"}, 404)
            except (ValueError, KeyError) as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 500)

    return Handler


def create_server(host: str, port: int, data_dir: Path, start_daemon: bool = True) -> tuple[ThreadingHTTPServer, AppRuntime]:
    runtime = AppRuntime(data_dir=data_dir, start_daemon=start_daemon)
    server = ThreadingHTTPServer((host, port), make_handler(runtime))
    return server, runtime

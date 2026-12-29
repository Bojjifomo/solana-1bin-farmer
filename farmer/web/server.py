"""Stdlib ThreadingHTTPServer + background position, scan and arena threads (port 8877)."""
from __future__ import annotations

import ipaddress
import json
import math
import mimetypes
import os
import platform
import re
import threading
import time
import urllib.parse
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .. import __version__
from ..core import api, lab_history, node_bridge, notify
from ..core.backlog import Backlog, CodeWatch, disk_commit
from ..core.backtester import run_strategy_matrix, stress_tape, validate_tape
from ..core.engine import FarmerEngine
from ..core.chain_feed import ChainFeed, rpc_accounts
from ..core.coin_lab import CoinLab, router_swap_cost
from ..core.model_study import ModelStudy
from ..core.journal import JournalStore
from ..core.paper_arena import LiveFeed, PaperArena
from ..core.paper_sim import normalize_bins, observation_from_row, quote_price_sol
from ..core.rehearsal import rehearse
from ..core.screener import ActiveBinScreener
from ..core.settings import SettingsStore, atomic_write_text
from ..core.strategy_lock import entry_blocks

WEB_DIR = Path(__file__).resolve().parent
MAX_BODY_BYTES = 1_000_000
DEPTH_TTL_SEC = 10.0
DEPTH_RADIUS = 8  # The executor clamps its radius here.
POOL_ID = re.compile(r"[A-Za-z0-9]{1,64}")
LOOPS = (("positions", "farmer", "poll_interval_sec", 4), ("scan", "screener", "scan_interval_sec", 45),
         ("arena", "arena", "poll_sec", 10))
STATIC_TYPES = {".html", ".css", ".js", ".svg", ".png", ".ico"}

# This machine and Tailscale (CGNAT range and its IPv6 prefix). Extend with FARMER_ALLOWED_CLIENTS.
DEFAULT_CLIENTS = "127.0.0.0/8,::1/128,100.64.0.0/10,fd7a:115c:a1e0::/48"


class BadRequest(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def allowed_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    extra = os.environ.get("FARMER_ALLOWED_CLIENTS", "")
    networks = []
    for item in f"{DEFAULT_CLIENTS},{extra}".split(","):
        if item.strip():
            try:
                networks.append(ipaddress.ip_network(item.strip(), strict=False))
            except ValueError as exc:
                raise RuntimeError(f"FARMER_ALLOWED_CLIENTS has an invalid network: {item.strip()}") from exc
    return networks


def client_allowed(address: str, networks: list) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip in network for network in networks if network.version == ip.version)


def host_allowed(header: str | None) -> bool:
    """DNS rebinding always needs a hostname the attacker controls, so names are allowlisted."""
    try:
        parts = urllib.parse.urlsplit(f"//{header or ''}")
        host, _ = parts.hostname, parts.port
    except ValueError:
        return False
    if not host or parts.username is not None or parts.path or parts.query or parts.fragment:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    names = {n.strip().lower() for n in os.environ.get("FARMER_ALLOWED_HOSTS", "").split(",") if n.strip()}
    return host == "localhost" or host in names or host.endswith((".ts.net", ".local"))


def same_origin(origin: str | None, host: str | None, fetch_site: str | None) -> bool:
    """Browsers always send Origin on a POST. Command-line clients may omit it."""
    if fetch_site and fetch_site not in ("same-origin", "none"):
        return False
    if origin is None:
        return True
    try:
        parts = urllib.parse.urlsplit(origin)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and parts.netloc.lower() == (host or "").lower()


def json_safe(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value


class DepthCache:
    """Short TTL and one subprocess per pool, with at most two running at once."""

    def __init__(self, ttl: float = DEPTH_TTL_SEC):
        self.ttl = ttl
        self._guard = threading.Lock()
        self._entries: dict[str, tuple[float, Any]] = {}
        self._pool_locks: dict[str, threading.Lock] = {}
        self._slots = threading.BoundedSemaphore(2)

    def get(self, key: str, load) -> tuple[Any, bool]:
        with self._guard:
            now = time.monotonic()
            for old in [k for k, (at, _) in self._entries.items() if now - at > self.ttl]:
                del self._entries[old]
                self._pool_locks.pop(old, None)
            lock = self._pool_locks.setdefault(key, threading.Lock())
        with lock:
            with self._guard:
                hit = self._entries.get(key)
            if hit and time.monotonic() - hit[0] <= self.ttl:
                return hit[1], True
            with self._slots:
                value = load()
            with self._guard:
                self._entries[key] = (time.monotonic(), value)
            return value, False


class AppRuntime:
    def __init__(self, data_dir: Path, start_daemon: bool = True):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.backlog = Backlog(self.data_dir)
        self.code = CodeWatch()
        self.settings = SettingsStore(self.data_dir)
        self.journal = JournalStore(self.data_dir)
        self.engine = FarmerEngine(self.data_dir, self.journal)
        self.screener = ActiveBinScreener(self.data_dir)
        self.engine.on_live_call = self._live_call
        self._seen_events = self._event_keys()
        self._rehearsal_lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._threads: list[threading.Thread] = []
        self._state_lock = threading.Lock()
        self.loop_errors: dict[str, dict[str, Any]] = {}
        self.depth_cache = DepthCache()
        self.candle_cache = DepthCache(60)
        self.share_history: dict[str, deque] = {}
        self._wallet: tuple[float, dict[str, Any]] | None = None
        watch = self.backlog.watch
        self.arena = PaperArena(self.data_dir, self.journal, LiveFeed(
            inspect=watch("chain.read", lambda pool: node_bridge.inspect_active_bin(pool, radius=5)),
            get_pool=watch("meteora.pool", api.get_pool)))
        chain = lambda: ChainFeed(self.arena.usage, get_pool=watch("meteora.pool", api.get_pool),  # Shares the RPC budget.
                                  accounts=watch("study.read", rpc_accounts))
        self.lab = CoinLab(self.data_dir, self.journal, chain(), swap_cost=watch("jupiter.quote", router_swap_cost))
        self.study = ModelStudy(self.data_dir, self.journal, chain(), swap_cost=watch("jupiter.quote", router_swap_cost))
        self._watch_path = self.data_dir / "watchlist.json"
        self.watchlist: set[str] = self._load_watchlist()
        self.feed: list[dict[str, Any]] = []

        self.push_feed("SYSTEM", f"Solana 1-Bin Farmer v{__version__} started")
        # Initial scan so the first page load has immediate data (read-only on-chain inspect when online)
        self.scan_now(inspect_onchain=(os.environ.get("FARMER_OFFLINE") != "1"))
        if start_daemon:
            # Separate threads: a slow scan must never delay a stop loss.
            for name, run in (("positions", self._position_loop), ("scan", self._scan_loop),
                              ("arena", self._arena_loop)):
                thread = threading.Thread(target=run, daemon=True, name=f"farmer-{name}")
                self._threads.append(thread)
                thread.start()

    def _load_watchlist(self) -> set[str]:
        if not self._watch_path.exists():
            return set()
        try:
            return set(json.loads(self._watch_path.read_text(encoding="utf-8")))
        except Exception:
            return set()

    def toggle_watch(self, pool: str) -> list[str]:
        with self._state_lock:
            watched = self.watchlist ^ {pool}
            atomic_write_text(self._watch_path, json.dumps(sorted(watched)))
            self.watchlist = watched
        self.push_feed("WATCH", f"{'Added' if pool in watched else 'Removed'} {pool[:8]}.. watchlist")
        return sorted(watched)

    def push_feed(self, kind: str, msg: str) -> None:
        with self._state_lock:
            self.feed = [{"ts": int(time.time()), "kind": kind, "msg": msg}, *self.feed][:40]
        if kind == "ATTENTION":
            self.backlog.issue("app", msg)
        else:
            self.backlog.action(kind, msg)

    def _live_call(self, action: str, ms: float, result: Any) -> None:
        ok = isinstance(result, dict) and result.get("ok") is True
        self.backlog.step(f"live.{action}", ms, ok=ok)
        if not ok:
            self.backlog.issue(f"live.{action}", ((result.get("cause") or result.get("error")) if isinstance(result, dict) else "") or "No answer")

    def _event_keys(self) -> dict[tuple, dict[str, Any]]:
        return {(t["task_id"], e["ts"], e["kind"], e["msg"]): t
                for t in self.engine.task_snapshot(include_closed=True) for e in reversed(t["events"])}

    def log_task_events(self) -> None:
        """Copy new task events into the backlog."""
        keys = self._event_keys()
        for key in [k for k in keys if k not in self._seen_events]:
            task, (_, _, kind, msg) = keys[key], key
            line = f"{'paper' if task['dry_run'] else 'LIVE'} {task['symbol']} {task['task_id']}: {msg}"
            if kind in ("ATTENTION", "PREFLIGHT", "CAUSE"):
                self.backlog.issue(f"task.{kind.lower()}", line)
            else:
                self.backlog.action(kind, line)
        self._seen_events = keys

    def stalled_loops(self) -> list[str]:
        """Only loops that have run at least once can be called stalled."""
        cfg, out = self.settings.load(), []
        for name, section, key, default in LOOPS:
            last = (self.backlog.steps.get(f"loop.{name}") or {}).get("last")
            every = max(5.0, float((cfg.get(section) or {}).get(key, default)))
            since = time.time() - max(last or 0, self.code.started_at)
            if self._threads and last and since > 5 * every + 60:
                out.append(f"The {name} loop has not finished a run for {since / 60:.0f} minutes.")
        return out

    def backlog_view(self) -> dict[str, Any]:
        self.log_task_events()
        view = self.backlog.view()
        return {**view, "findings": [*self.stalled_loops(), *view["findings"]], "stale_code": self.code.stale()}

    def backlog_report(self) -> str:
        self.log_task_events()
        exec_ok, exec_msg = node_bridge.executor_ready()
        lab, up = self.lab.view(), (time.time() - self.code.started_at) / 3600
        rows = [f"{c['symbol']} {'running' if c['running'] else 'stopped'} {(time.time() - c['started_at']) / 3600:.1f}h, "
                f"fee {c['fee_pct']}%, swap {c['swap_cost_pct']}%, leader {c['leader']}: "
                + ", ".join(f"{x['key']} {x['net_sol']:+.4f} ({x['cycles']} closed, {x['excluded']} gaps)" for x in c["lanes"])
                for c in lab["coins"]]
        tasks = [f"{t['symbol']} {t['task_id']} {'paper' if t['dry_run'] else 'LIVE'} {t['status']} {t['side']} "
                 f"net {t['pnl_sol']:+.4f} {t['last_error']}".strip()
                 for t in self.engine.task_snapshot(include_closed=False)]
        extra = self.stalled_loops()
        if self.code.stale():
            extra.insert(0, "The server is running older code than the files on disk. Restart it before anything else.")
        context = {
            "Version": f"{__version__}, commit running {self.code.commit}, commit on disk {disk_commit()}, up {up:.1f}h",
            "System": f"Python {platform.python_version()}, {platform.system()} {platform.machine()}",
            "Executor": exec_msg if not exec_ok else "ready",
            "Mode": f"offline {os.environ.get('FARMER_OFFLINE') == '1'}, FARMER_LIVE {os.environ.get('FARMER_LIVE') == '1'}, "
                    f"own RPC {bool(os.environ.get('SOLANA_RPC_URL') or os.environ.get('HELIUS_API_KEY'))}",
            "Radar": f"{self.screener.source}, {len(self.screener.last_rows)} pools, scanned "
                     f"{time.time() - (self.screener.last_scan_at or time.time()):.0f}s ago, error {self.screener.last_error}",
            "RPC today": f"{self.arena.feed.usage.get('calls', 0)} of {self.arena.feed.usage.get('cap', '?')} calls, {self.arena.feed.error or 'no feed error'}",
            "Changed settings": self.settings.overlay() if not self.settings.error else f"unreadable: {self.settings.error}",
            "Open tasks": "; ".join(tasks) or "none",
            "Coin Lab": " | ".join(rows) or lab["error"] or "empty",
            "Model Study": f"{'on' if self.study.enabled else 'off'}, {len(self.study.results)} trials, "
                           f"{len(self.study.coins)} running, {self.study.discarded} discarded, {self.study.error or 'no error'}",
        }
        return self.backlog.report(context, extra)

    def rehearse(self, pool: str, size_sol: float, owner: str) -> dict[str, Any]:
        row = next((r for r in self.screener.last_rows if r["pool"] == pool), None)
        if not row or row.get("sample"):
            raise ValueError("The rehearsal needs a pool from a live scan")
        if not self._rehearsal_lock.acquire(blocking=False):
            raise ValueError("A rehearsal is already running")
        try:
            result = rehearse(row, size_sol, self.settings.load(), owner)
        finally:
            self._rehearsal_lock.release()
        for step in result["steps"]:
            if step["status"] == "fail":
                self.backlog.issue("rehearsal", f"{step['name']}: {step['detail']}")
        self.backlog.set_rehearsal(result)
        return self.backlog.rehearsal

    def note_error(self, where: str, exc: object) -> None:
        """Keep the cause of a failure visible. The same failure in a row is kept once, with a count."""
        detail = f"{type(exc).__name__}: {exc}" if isinstance(exc, BaseException) else str(exc)
        msg = f"{where}: {node_bridge.scrub(detail)}"
        with self._state_lock:
            old = next((r for r in self.feed if r["kind"] == "ERROR" and r["msg"] == msg), None)
            row = {"ts": int(time.time()), "kind": "ERROR", "msg": msg, "count": (old or {}).get("count", 0) + 1}
            self.feed = [row, *(r for r in self.feed if r is not old)][:40]

    def stop(self) -> None:
        self._stop_evt.set()
        self.backlog.flush()

    def scan_now(self, inspect_onchain: bool = False) -> dict[str, Any]:
        with self._scan_lock:
            return self._scan(inspect_onchain)

    def _scan(self, inspect_onchain):
        cfg = self.settings.load()
        result = self.screener.scan(cfg, inspect_onchain=inspect_onchain)
        if self.screener.last_error:
            self.backlog.issue("scan", self.screener.last_error)

        self._remember_depth(result["pools"], float((cfg.get("farmer") or {}).get("default_start_sol", 0.5)))
        for row in result["pools"]:
            try:
                self.engine.observe_crowding(row, cfg)
            except (ValueError, RuntimeError):
                self.push_feed("ATTENTION", "Check crowding exit and position receipts")

        # Dispatch Telegram sniper alerts for high-conviction setups
        for row in self.screener.due_alerts(cfg):
            notify.send_telegram(notify.format_opportunity_alert(row))

        # Optional Auto-Spawn guardrailed execution
        acfg = cfg.get("auto_spawn") or {}
        if acfg.get("enabled"):
            min_score = float(acfg.get("min_score") or 72)
            for row in result.get("pools", []):
                if row.get("hard_bans") or not row.get("passes_gates") or float(row.get("score") or 0) < min_score:
                    continue
                ok, _ = self.engine.can_auto_spawn(row["pool"], row["token_mint"], cfg)
                if ok:
                    try:
                        if acfg.get("dry_run") is False:
                            self._refuse_unsafe_settings()
                            row = self.screener.live_candidate(row["pool"], float(acfg.get("start_sol") or .25), cfg)
                        self.engine.create_task(
                            pool=row["pool"],
                            symbol=row["symbol"],
                            token_mint=row["token_mint"],
                            bin_step_bps=int(row["bin_step_bps"]),
                            base_fee_pct=float(row["base_fee_pct"]),
                            bins=int(acfg.get("bins") or 1),
                            start_sol=float(acfg.get("start_sol") or 0.25),
                            dry_run=acfg.get("dry_run") is not False,
                            **paper_anchor(row),
                            limits=(cfg.get("farmer") or {}).get("default_limits"),
                            rebalance_delay_sec=int((cfg.get("farmer") or {}).get("rebalance_delay_sec", 8)),
                            min_oos_bins=int((cfg.get("farmer") or {}).get("min_oos_bins", 1)),
                            max_consecutive_down_flips=int((cfg.get("farmer") or {}).get("max_consecutive_down_flips", 6)),
                            max_hold_hours=(cfg.get("farmer") or {}).get("max_hold_hours", 4.0),
                            cfg=cfg,
                        )
                    except Exception as exc:
                        self.push_feed("ATTENTION", f"Auto-spawn skipped {row['symbol']}: {str(exc)[:80]}")
        return result

    def _refuse_unsafe_settings(self) -> None:
        if self.settings.error:
            raise ValueError(f"Live opens are blocked: {self.settings.error}. Reset settings first.")

    def _remember_depth(self, rows: list[dict[str, Any]], size: float) -> None:
        """Keep verified depth for paper exits and the crowding sparkline. Estimates are never stored."""
        market, seen = {}, set()
        for row in rows:
            obs = observation_from_row(row)
            if not obs:
                continue
            market[obs.pool] = obs
            seen.add(obs.pool)
            depth = obs.depth(obs.active_bin - 1)
            history = self.share_history.setdefault(obs.pool, deque(maxlen=120))
            if depth is not None and (not history or history[-1]["ts"] < obs.ts):
                history.append({"ts": obs.ts, "depth_sol": round(depth, 4),
                                "share_pct": round(100 * size / (size + depth), 3)})
        for pool in [p for p, h in self.share_history.items() if p not in seen and h and time.time() - h[-1]["ts"] > 86400]:
            del self.share_history[pool]
        self.engine.set_market(market)

    def wallet(self) -> dict[str, Any]:
        """Wallet status costs a subprocess and an RPC call, so share it for 30 seconds."""
        exec_ok, _ = node_bridge.executor_ready()
        if not exec_ok:
            return {"configured": False, "pubkey": None, "balanceSol": 0.0}
        cached = self._wallet
        if cached and time.monotonic() - cached[0] < 30:
            return cached[1]
        value = self.backlog.timed("chain.wallet", node_bridge.wallet_status)
        self._wallet = (time.monotonic(), value)
        return value

    def pool_depth(self, pool: str) -> dict[str, Any]:
        row = next((r for r in self.screener.last_rows if r["pool"] == pool), None)
        offline = os.environ.get("FARMER_OFFLINE") == "1"

        def load() -> dict[str, Any]:
            from ..core import ta as ta_mod

            exec_ok, _ = node_bridge.executor_ready()
            chain = self.backlog.timed("chain.read", node_bridge.inspect_active_bin, pool, radius=DEPTH_RADIUS) if exec_ok else {}
            return {"chain": chain if isinstance(chain, dict) and chain.get("ok") else {}, "ta": ta_mod.analyze_pool(pool)}

        found, cached = ({"chain": {}, "ta": {}}, False) if offline else self.depth_cache.get(pool, load)
        chain, row = found["chain"], row or {}
        sol_is_x = bool(chain.get("solIsX") if chain else row.get("sol_is_x"))
        bins = chain.get("bins") or row.get("bins_depth") or []
        source = "onchain" if chain else "scan" if row.get("depth_verified") else "estimated"
        normalized = normalize_bins(bins, sol_is_x) or {}
        raw_active = chain.get("activeBinId") if chain else (row.get("active_bin_id") if source == "scan" else 0)
        active = (-raw_active if sol_is_x else raw_active) if isinstance(raw_active, int) else 0
        return {
            "ok": True, "pool": pool, "onchain_verified": bool(chain), "cached": cached, "source": source,
            "near_bin3_sol_eq": chain.get("nearBin3SolEq"), "near_bin5_sol_eq": chain.get("nearBin5SolEq"),
            "bins": bins, "radius": DEPTH_RADIUS,
            # Same bins, oriented so negative offsets are always the SOL side.
            "view": [{"offset": i - active, "sol": b["sol"], "tok_sol_eq": b["total"] - b["sol"], "total": b["total"]}
                     for i, b in sorted(normalized.items()) if abs(i - active) <= DEPTH_RADIUS],
            "active_bin": active if source != "estimated" else None,
            "observed_at": chain.get("observedAt") or (row.get("oldest_observation") if source == "scan" else None),
            "effective_fee_pct": chain.get("effectiveFeePct") if chain else row.get("effective_fee_pct"),
            "base_fee_pct": chain.get("baseFeePct") if chain else row.get("base_fee_pct"),
            "bin_step_bps": row.get("bin_step_bps") or chain.get("binStep"),
            "history": list(self.share_history.get(pool, ())),
            "ta": found["ta"] or ({"ta_signal": row.get("ta_signal", "NEUTRAL"), "ta_pass": row.get("ta_pass", False),
                                   "ta_summary": row.get("ta_summary", "")} if row else {}),
        }

    def candles(self, pool: str) -> list[dict[str, float]]:
        """Eight hours of 5-minute bars, priced in SOL. Empty when offline or unavailable."""
        if os.environ.get("FARMER_OFFLINE") == "1":
            return []
        rows, _ = self.candle_cache.get(pool, lambda: self.backlog.timed("meteora.candles", api.get_ohlcv, pool, "5m", 8))
        row = next((r for r in self.screener.last_rows if r["pool"] == pool), None) or {}
        bars: dict[int, dict[str, float]] = {}
        for r in rows:
            try:
                o, h, low, c = (float(r[k]) for k in ("open", "high", "low", "close"))
                if min(o, h, low, c) <= 0:
                    continue
                if row.get("sol_is_x"):  # The pool quotes SOL in tokens, so flip it.
                    o, h, low, c = 1 / o, 1 / low, 1 / h, 1 / c
                bars[int(r["timestamp"])] = {"open": o, "high": h, "low": low, "close": c}
            except (KeyError, TypeError, ValueError):
                continue
        return [{"time": t, **bars[t]} for t in sorted(bars)]

    def poll_active_tasks(self) -> None:
        cfg = self.settings.load()
        offline = os.environ.get("FARMER_OFFLINE") == "1"
        # Real money first: a slow paper quote must not hold up a live stop loss.
        for row in sorted(self.engine.list_tasks(include_closed=False), key=lambda r: r["dry_run"]):
            if row["status"] != "RUNNING":
                continue
            tid = row["task_id"]
            if row["dry_run"]:
                # In live-network dry-run, try reading live Meteora price; in offline mode leave manual/sim step
                if not offline:
                    try:
                        price = quote_price_sol(api.get_pool(row["pool"]).get("current_price"), row["sol_is_x"])
                        if price is not None:
                            self.engine.observe_price(tid, price, time.time(), cfg)
                    except Exception as exc:
                        self._loop_failed("positions", exc)
                continue

            # Live position: read on-chain active bin + position state
            if not offline and row.get("position_pubkey"):
                st = self.backlog.timed("chain.position", node_bridge.run_executor, [
                    "--action", "position_state", "--pool", row["pool"],
                    "--position", row["position_pubkey"],
                ], timeout=20)
                if st.get("ok"):
                    try:
                        self.engine.step_task(tid, new_active_bin_id=int(st["activeBinId"]),
                                              new_price=float(st["activePrice"]), cfg=cfg, position=st)
                    except (RuntimeError, ValueError) as exc:
                        self.push_feed("ATTENTION", f"Review execution for task {tid}")
                        self.note_error(f"task {tid}", exc)
                else:
                    self.note_error(f"position read {tid}", st.get("cause") or st.get("error") or "no answer")

    def _loop_failed(self, name: str, exc: Exception) -> None:
        self.backlog.failure(f"loop.{name}", exc)
        self.loop_errors[name] = {"ts": int(time.time()), "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        self.note_error(f"background {name}", exc)

    def _run_loop(self, name: str, work, section: str, key: str, default: float, minimum: float) -> None:
        while not self._stop_evt.is_set():
            wait = default
            try:
                wait = max(minimum, float((self.settings.load().get(section) or {}).get(key, default)))
                started = time.monotonic()
                try:
                    work()
                finally:
                    self.backlog.step(f"loop.{name}", 1000 * (time.monotonic() - started))
            except Exception as exc:  # A background loop must survive any single failure.
                self._loop_failed(name, exc)
            self._stop_evt.wait(wait)

    def _position_loop(self) -> None:
        def work() -> None:
            try:
                self.poll_active_tasks()
            finally:
                self.log_task_events()

        self._run_loop("positions", work, "farmer", "poll_interval_sec", 4, 2)

    def _scan_loop(self) -> None:
        # Startup already scanned once.
        self._stop_evt.wait(max(15, float((self.settings.load().get("screener") or {}).get("scan_interval_sec", 45))))
        self._run_loop("scan", lambda: self.scan_now(inspect_onchain=(os.environ.get("FARMER_OFFLINE") != "1")),
                       "screener", "scan_interval_sec", 45, 15)

    def _arena_loop(self) -> None:
        self._run_loop("arena", self.paper_tick, "arena", "poll_sec", 10, 5)

    def paper_tick(self) -> None:
        try:
            self.lab.tick(self.settings.load())
        except Exception as exc:  # The lab must not stop the arena.
            self._loop_failed("lab", exc)
        try:
            live = self.screener.source == "live-meteora"
            self.study.tick(self.settings.load(), rows=self.screener.last_rows if live else [])
        except Exception as exc:
            self._loop_failed("study", exc)
        self.arena_tick()

    def start_lab(self, pool: str, size_sol: float) -> dict[str, Any]:
        row = next((r for r in self.screener.last_rows if r["pool"] == pool), None)
        if os.environ.get("FARMER_OFFLINE") == "1" or not row or row.get("sample") or self.screener.source != "live-meteora":
            raise ValueError("The Coin Lab needs a pool from a live scan")
        rug = ({"verified": True, "tax_pct": row["tax_pct"]} if row.get("tax_verified")
               else api.rugcheck_summary(row["token_mint"]))
        coin = self.lab.start(row, size_sol, self.settings.load(), rug)
        self.push_feed("LAB", f"Testing {row['symbol']} on paper at {size_sol} SOL")
        return coin

    def lab_view(self) -> dict[str, Any]:
        view = self.lab.view()
        return {**view, "history": lab_history.compile_runs(self.journal.lab_cycles(), view["coins"])}

    def set_study(self, enabled: bool) -> dict[str, Any]:
        if enabled and os.environ.get("FARMER_OFFLINE") == "1":
            raise ValueError("The Model Study needs live market data and is unavailable offline")
        self.study.set_enabled(enabled)
        self.push_feed("STUDY", "Model Study started on paper" if enabled else "Model Study stopped")
        return self.study.view()

    def arena_tick(self) -> None:
        rows, scanned = self.screener.last_rows, self.screener.last_scan_at
        self.arena.tick(rows, self.settings.load(), source=self.screener.source, scan_age=time.time() - scanned)

    def set_arena(self, enabled: bool) -> dict[str, Any]:
        if enabled and os.environ.get("FARMER_OFFLINE") == "1":
            raise ValueError("The arena needs live market data and is unavailable offline")
        if enabled and self.arena.error:
            raise ValueError(self.arena.error)
        cfg = self.settings.update({"arena": {"enabled": enabled}})
        self.push_feed("ARENA", "Paper Arena started" if enabled else "Paper Arena stopped taking entries")
        return self.arena.publish(cfg)

    def strategy_view(self) -> dict[str, Any]:
        lock = self.arena.lock_store.view()
        current = lock["current"]
        blocks = {r["pool"]: entry_blocks(current["params"], r) for r in self.screener.last_rows} if current else {}
        return {**lock, "entry_blocks": blocks}


def paper_anchor(row: dict[str, Any]) -> dict[str, Any]:
    """Entry price in SOL per token. Without an on-chain quote the first poll sets the anchor."""
    sol_is_x, active = bool(row.get("sol_is_x")), int(row.get("active_bin_id") or 0)
    anchor = {"sol_is_x": sol_is_x, "active_bin_id": -active if sol_is_x else active}
    if row.get("price_sol") and row.get("active_bin_id") is not None:
        return {**anchor, "entry_price": float(row["price_sol"]), "price_unit": "sol"}
    usd, sol_usd = float(row.get("token_price_usd") or 0), float(row.get("sol_price_usd") or 0)
    return {**anchor, "entry_price": usd / sol_usd if usd > 0 and sol_usd > 0 else 1.0, "price_unit": ""}


def make_handler(runtime: AppRuntime):
    networks = allowed_networks()

    class Handler(BaseHTTPRequestHandler):
        timeout = 30  # Drop idle or trickling connections.
        _started, _body, _logged = 0.0, None, False

        def _allowed(self) -> bool:
            if not client_allowed(self.client_address[0], networks):
                self._send_json({"ok": False, "error": "This network is not allowed. See FARMER_ALLOWED_CLIENTS."}, 403)
                return False
            if not host_allowed(self.headers.get("Host")):
                self._send_json({"ok": False, "error": "Unrecognized Host. See FARMER_ALLOWED_HOSTS."}, 403)
                return False
            return True

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, payload: Any, status: int = 200) -> None:
            try:
                text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            except ValueError:
                text = json.dumps(json_safe(payload), ensure_ascii=False, allow_nan=False)
            self._record(status, str(payload.get("error") or "") if isinstance(payload, dict) else "")
            body = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if status in (400, 403, 413):
                self.close_connection = True  # An unread body may remain.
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
            """An absent body is `{}`. Anything present must be one complete JSON object."""
            header = (self.headers.get("Content-Length") or "0").strip()
            if self.headers.get("Transfer-Encoding") or not header.isdigit():
                raise BadRequest("A valid Content-Length is required")
            length = int(header)
            if length > MAX_BODY_BYTES:
                raise BadRequest("Request body is too large", 413)
            if length == 0:
                return {}
            raw = self.rfile.read(length)

            def refuse(name: str) -> None:
                raise ValueError(name)

            try:
                data = json.loads(raw.decode("utf-8"), parse_constant=refuse)
            except (ValueError, RecursionError) as exc:
                raise BadRequest("Request body is not valid JSON") from exc
            if len(raw) != length or not isinstance(data, dict):
                raise BadRequest("Request body must be a JSON object")
            self._body = data
            return data

        def _recorded(self, handle) -> None:
            self._started = time.monotonic()
            try:
                handle()
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass  # The browser left.
            except Exception as exc:
                self._crashed(exc)

        def _crashed(self, exc: Exception) -> None:
            path = urllib.parse.urlparse(self.path).path
            runtime.backlog.failure(path, exc)
            runtime.note_error(f"{self.command} {path}", exc)
            self._logged = True
            self._send_json({"ok": False, "error": str(exc) or type(exc).__name__}, 500)

        def _record(self, status: int, error: str) -> None:
            """Called just before an API answer leaves, so the next backlog read already includes it."""
            path = urllib.parse.urlparse(self.path).path
            if not path.startswith("/api/") or status == 403:
                return
            ms = 1000 * (time.monotonic() - self._started)
            route = re.sub(r"^/api/(tasks|pool)/[^/]+/", r"/api/\1/*/", path)
            if status != 404:
                runtime.backlog.step(f"{self.command} {route}", ms, ok=status < 500)
            sent = {k: v for k, v in (self._body or {}).items() if k not in ("events", "owner")}
            if status >= 400 and not self._logged:
                runtime.backlog.issue(f"{self.command} {path}", f"{status} {error}",
                                      level="error" if status >= 500 or status == 404 else "warn", detail=sent or "")
            elif self.command == "POST" and not path.startswith("/api/backlog"):
                runtime.backlog.action("USER", f"{path} {json.dumps(sent, default=str)} ({ms:.0f}ms)")

        def do_GET(self) -> None:  # noqa: N802
            self._recorded(self._get)

        def do_POST(self) -> None:  # noqa: N802
            self._recorded(self._post)

        def _serve_static(self, rel: str) -> None:
            rel = "index.html" if rel in ("", "/") else rel.lstrip("/")
            target = (WEB_DIR / rel).resolve()
            if (not target.is_relative_to(WEB_DIR.resolve()) or not target.is_file()
                    or target.suffix not in STATIC_TYPES):
                self._send_json({"ok": False, "error": "Not found"}, 404)
                return
            mime, _ = mimetypes.guess_type(str(target))
            data = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; connect-src 'self'; img-src 'self'; "
                             "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def _get(self) -> None:
            if not self._allowed():
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/api/status":
                exec_ok, exec_msg = node_bridge.executor_ready()
                w = runtime.wallet()
                tasks = runtime.engine.task_snapshot(include_closed=False)
                self._send_json(
                    {
                        "ok": True,
                        "version": __version__,
                        "offline": os.environ.get("FARMER_OFFLINE") == "1",
                        "live_enabled": (os.getenv("FARMER_LIVE") == "1" and os.getenv("FARMER_OFFLINE") != "1"
                                         and exec_ok and bool(w.get("configured"))),
                        "requires_attention": [t["task_id"] for t in tasks if t["status"] == "requires_attention"],
                        "executor_ready": exec_ok,
                        "executor_msg": exec_msg,
                        "wallet": w,
                        "telegram_configured": notify.is_configured(),
                        "active_tasks": len(tasks),
                        "running_tasks": sum(1 for t in tasks if t["status"] == "RUNNING"),
                        "regime": runtime.screener.last_regime,
                        "scanned_at": runtime.screener.last_scan_at,
                        "source": runtime.screener.source,
                        "settings_error": runtime.settings.error,
                        "loop_errors": dict(runtime.loop_errors),
                        "recorder_capped": runtime.screener.recorder.capped,
                    }
                )
                return

            if path == "/api/arena":
                self._send_json({"ok": True, **runtime.arena.snapshot(runtime.settings.load()),
                                 "strategy": runtime.strategy_view()})
                return

            if path == "/api/backlog":
                self._send_json({"ok": True, **runtime.backlog_view()})
                return

            if path == "/api/backlog/report":
                self._send_json({"ok": True, "day": runtime.backlog.day, "report": runtime.backlog_report()})
                return

            if path == "/api/lab":
                self._send_json({"ok": True, **runtime.lab_view()})
                return

            if path == "/api/study":
                self._send_json({"ok": True, **runtime.study.view()})
                return

            if path == "/api/lab/report":
                self._send_json({"ok": True, "report": lab_history.report(runtime.lab_view())})
                return
            if path == "/api/lab/coin":
                coin_id = (qs.get("id") or [""])[0]
                self._send_json({"ok": True, "id": coin_id, **runtime.lab.chart(coin_id),
                                 "cycles": lab_history.cycles(runtime.journal.lab_cycles(), coin_id)})
                return
            if path == "/api/study/coins":
                self._send_json({"ok": True, "coins": runtime.study.coin_rows()})
                return
            if path == "/api/study/report":
                self._send_json({"ok": True, "report": runtime.study.report()})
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
                self._send_json({"ok": True, "tasks": runtime.engine.task_snapshot(include_closed=include_closed)})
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
                loaded = runtime.settings.load()
                self._send_json({"ok": True, "settings": loaded, "error": runtime.settings.error})
                return

            if path == "/api/watchlist":
                self._send_json({"ok": True, "watchlist": sorted(runtime.watchlist)})
                return

            if path == "/api/feed":
                self._send_json({"ok": True, "feed": runtime.feed})
                return

            if path.startswith("/api/pool/") and path.endswith(("/depth", "/candles")):
                pool_addr, _, kind = path[len("/api/pool/"):].rpartition("/")
                if not POOL_ID.fullmatch(pool_addr):
                    self._send_json({"ok": False, "error": "Invalid pool address"}, 400)
                    return
                self._send_json(runtime.pool_depth(pool_addr) if kind == "depth"
                                else {"ok": True, "candles": runtime.candles(pool_addr)})
                return

            self._serve_static(path)

        def _post(self) -> None:
            if not self._allowed():
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if not same_origin(self.headers.get("Origin"), self.headers.get("Host"), self.headers.get("Sec-Fetch-Site")):
                self._send_json({"ok": False, "error": "Cross-origin action refused"}, 403)
                return

            try:
                body = self._read_json()
                if path == "/api/arena/start" or path == "/api/arena/stop":
                    self._send_json({"ok": True, **runtime.set_arena(path.endswith("start"))})
                    return

                if path == "/api/backlog/note":
                    self._send_json({"ok": True, "note": runtime.backlog.note(str(body.get("text") or ""), str(body.get("view") or ""))}, 201)
                    return

                if path == "/api/backlog/client":
                    items = body.get("items")
                    for item in (items if isinstance(items, list) else [])[:20]:
                        if isinstance(item, dict):
                            runtime.backlog.issue("browser", str(item.get("msg") or "")[:500],
                                                  detail=str(item.get("detail") or "")[:500])
                    self._send_json({"ok": True})
                    return

                if path == "/api/backlog/rehearse":
                    result = runtime.rehearse(str(body.get("pool") or ""), float(body.get("size_sol") or 0.5),
                                              str(body.get("owner") or "").strip())
                    self._send_json({"ok": True, "rehearsal": result})
                    return

                if path == "/api/lab/start":
                    coin = runtime.start_lab(str(body.get("pool") or ""), float(body.get("size_sol") or 0.5))
                    self._send_json({"ok": True, "id": coin["id"]}, 201)
                    return

                if path in ("/api/lab/stop", "/api/lab/remove"):
                    action = runtime.lab.stop if path.endswith("stop") else runtime.lab.remove
                    action(str(body.get("id") or ""))
                    self._send_json({"ok": True, **runtime.lab_view()})
                    return

                if path == "/api/study":
                    if not isinstance(body.get("enabled"), bool):
                        raise ValueError("enabled must be true or false")
                    self._send_json({"ok": True, **runtime.set_study(body["enabled"])})
                    return

                if path == "/api/arena/preset":
                    cfg = runtime.settings.load()
                    if body.get("id") != "D":
                        raise ValueError("Only preset D can be edited")
                    patch = body.get("params")
                    if patch is not None and not isinstance(patch, dict):
                        raise ValueError("params must be an object, or null to restore the control")
                    preset = runtime.arena.edit_control(patch, cfg, str(body.get("name") or ""))
                    self._send_json({"ok": True, "preset": preset})
                    return

                if path == "/api/strategy/lock":
                    entry = runtime.arena.lock_strategy(str(body.get("strategy_id") or ""), runtime.settings.load(),
                                                        body.get("confirm"), body.get("override_reason"))
                    runtime.push_feed("LOCK", f"Strategy {entry['strategy_id']} locked (v{entry['version']})")
                    self._send_json({"ok": True, "lock": entry}, 201)
                    return

                if path == "/api/strategy/unlock":
                    if body.get("confirm") is not True:
                        raise ValueError("Explicit confirmation is required")
                    runtime.arena.lock_store.unlock()
                    self._send_json({"ok": True})
                    return

                if path == "/api/screener/scan":
                    res = runtime.scan_now(inspect_onchain=bool(body.get("inspect_onchain", False)))
                    runtime.push_feed("SCAN", f"Scanned {len(res.get('pools', []))} pools ({res.get('source')})")
                    self._send_json({"ok": True, **res})
                    return

                if path == "/api/watchlist/toggle":
                    pool = str(body.get("pool") or "").strip()
                    if not pool:
                        self._send_json({"ok": False, "error": "pool is required"}, 400)
                        return
                    self._send_json({"ok": True, "watchlist": runtime.toggle_watch(pool)})
                    return

                if path == "/api/backtest":
                    if body.get("mode") in ("stress", "tape"):
                        events = stress_tape() if body["mode"] == "stress" else body.get("events", [])
                        if not isinstance(events, list):
                            raise ValueError("Expected an event list")
                        self._send_json({"ok": True, **validate_tape(events)})
                        return
                    res = run_strategy_matrix(
                        bin_step_bps=int(body.get("bin_step_bps") or 100),
                        base_fee_pct=float(body.get("base_fee_pct") or 2.0),
                        bins=max(1, min(15, int(body.get("bins") or 1))),
                        initial_sol=max(0.05, float(body.get("initial_sol") or 1.0)),
                        token_tax_pct=max(0.0, float(body.get("token_tax_pct") or 0.0)),
                        seed=int(body.get("seed") or 42),
                    )
                    runtime.push_feed(
                        "BACKTEST",
                        f"Ran 5-regime matrix ({res['inputs']['bin_step_bps']}bps/{res['inputs']['base_fee_pct']}%, {res['inputs']['bins']} bin)",
                    )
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
                    dry_run = body.get("dry_run") is not False
                    if not dry_run:
                        runtime._refuse_unsafe_settings()
                        matched = runtime.screener.live_candidate(pool, float(body.get("start_sol") or
                                                               fcfg.get("default_start_sol", .5)), cfg)
                        if matched.get("hard_bans"):
                            raise ValueError(", ".join(ban["label"] for ban in matched["hard_bans"]))
                        if body.get("token_mint", matched["token_mint"]) != matched["token_mint"]:
                            raise ValueError("Live mint mismatch")
                        body.update({k: matched[k] for k in ("symbol", "token_mint", "bin_step_bps", "base_fee_pct")})
                    anchor = paper_anchor(matched) if matched else {
                        "entry_price": float(body.get("entry_price") or 1.0),
                        "active_bin_id": int(body.get("active_bin_id") or 0)}
                    strategy_id = str(body.get("strategy_id") or "")
                    if strategy_id:
                        lock = runtime.arena.lock_store.view()["current"]
                        if not lock or lock["strategy_id"] != strategy_id:
                            raise ValueError("The locked strategy changed. Reload before starting.")
                    drop = body.get("crowding_drop_pct")
                    hold = body.get("max_hold_hours", fcfg.get("max_hold_hours", 4.0))
                    task = runtime.engine.create_task(
                        pool=pool,
                        symbol=str(body.get("symbol") or matched.get("symbol") or "TOKEN"),
                        token_mint=str(body.get("token_mint") or matched.get("token_mint") or ""),
                        bin_step_bps=int(body.get("bin_step_bps") or matched.get("bin_step_bps") or 100),
                        base_fee_pct=float(body.get("base_fee_pct") or matched.get("base_fee_pct") or 2.0),
                        bins=int(body.get("bins") or fcfg.get("default_bins", 1)),
                        start_sol=float(body.get("start_sol") or fcfg.get("default_start_sol", 0.5)),
                        dry_run=dry_run,
                        **anchor,
                        max_hold_hours=None if hold is None else float(hold),
                        crowding_drop_pct=None if drop is None else float(drop),
                        strategy_id=strategy_id,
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
                        if not task.dry_run or task.status != "RUNNING":
                            raise ValueError("Simulation requires a running paper task")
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
                        task.simulated = True
                        # First tick sets oor_since, second tick confirms after delay
                        runtime.engine.step_task(tid, new_active_bin_id=nxt_bin, new_price=nxt_price, now_ts=time.time(), cfg=cfg)
                        res = runtime.engine.step_task(tid, new_active_bin_id=nxt_bin, new_price=nxt_price, now_ts=now_ts, cfg=cfg)
                        self._send_json({"ok": True, **res})
                        return
                    if action == "reconcile":
                        resolution = str(body.get("resolution") or "pause").strip().lower()
                        note = str(body.get("note") or "")
                        t = runtime.engine.reconcile_task(tid, resolution=resolution, note=note)
                        runtime.push_feed("RECONCILED", f"Task {tid} reconciled ({resolution})")
                        self._send_json({"ok": True, "task": t.to_dict()})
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
            except BadRequest as exc:
                self._send_json({"ok": False, "error": str(exc)}, exc.status)
            except (ValueError, KeyError, TypeError, OverflowError) as exc:
                runtime.note_error(f"POST {path}", exc)
                self._send_json({"ok": False, "error": str(exc)}, 400)
            except (BrokenPipeError, ConnectionResetError):
                raise
            except Exception as exc:
                self._crashed(exc)

    return Handler


def create_server(host: str, port: int, data_dir: Path, start_daemon: bool = True) -> tuple[ThreadingHTTPServer, AppRuntime]:
    runtime = AppRuntime(data_dir=data_dir, start_daemon=start_daemon)
    server = ThreadingHTTPServer((host, port), make_handler(runtime))
    return server, runtime

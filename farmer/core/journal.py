"""Trade journal (JSONL storage, summary analytics, CSV export).

Live closes go to `journal.jsonl`. Paper closes go to `paper_journal.jsonl`, which also holds
the Paper Arena's cycles (`kind: "arena"`). Paper rows written to `journal.jsonl` by older
versions stay where they are, remain visible, and never count as arena evidence.
"""
from __future__ import annotations

import csv
import io
import json
import os
import threading
import time
from pathlib import Path
from typing import Any


SHADOW_KINDS = ("arena", "lab")


class JournalStore:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "journal.jsonl"
        self.paper_path = self.data_dir / "paper_journal.jsonl"
        self._lock = threading.Lock()
        self._cache: dict[Path, tuple[tuple[int, int], list[dict[str, Any]]]] = {}

    def record(self, entry: dict[str, Any]) -> dict[str, Any]:
        row = {
            "closed_at": int(time.time()),
            "schema_version": 3,
            **entry,
        }
        path = self.paper_path if row.get("dry_run") or row.get("kind") in SHADOW_KINDS else self.path
        line = json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n"
        with self._lock, path.open("ab+") as fh:
            if fh.tell():
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    line = "\n" + line  # Isolate a line torn by an earlier crash.
            fh.write(line.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        return row

    def _read(self, path: Path) -> list[dict[str, Any]]:
        with self._lock:
            try:
                stat = path.stat()
            except FileNotFoundError:
                return []
            key = (stat.st_mtime_ns, stat.st_size)
            cached = self._cache.get(path)
            if cached and cached[0] == key:
                return cached[1]
            rows: list[dict[str, Any]] = []
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
            self._cache[path] = (key, rows)
            return rows

    def list_entries(self, limit: int = 200) -> list[dict[str, Any]]:
        """Farmer task closes, newest first. Arena and Coin Lab cycles have their own views."""
        rows = self._read(self.path) + [r for r in self._read(self.paper_path) if r.get("kind") not in SHADOW_KINDS]
        rows = sorted(rows, key=lambda r: r.get("closed_at") or 0)
        rows.reverse()
        return rows[:limit]

    def arena_cycles(self) -> list[dict[str, Any]]:
        """Arena cycles in the order they were closed."""
        return [r for r in self._read(self.paper_path) if r.get("kind") == "arena"]

    def lab_cycles(self) -> list[dict[str, Any]]:
        """Coin Lab cycles in the order they were closed. Model Study shares the kind but not the variants."""
        return [r for r in self._read(self.paper_path) if r.get("kind") == "lab"]

    @staticmethod
    def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
        def total(key: str) -> float:
            return sum(float(r.get(key) or 0) for r in rows)

        count = max(1, len(rows))
        wins = sum(1 for r in rows if float(r.get("pnl_sol") or 0) > 0)
        return {
            "total_tasks": len(rows),
            "win_rate_pct": round(wins / count * 100.0, 1),
            "total_pnl_sol": round(total("pnl_sol"), 4),
            "total_fees_sol": round(total("fees_sol"), 4),
            "total_tx_costs_sol": round(total("tx_costs_sol"), 5),
            "avg_pnl_pct": round(total("pnl_pct") / count, 2),
            "total_rebalances": sum(int(r.get("rebalance_count") or 0) for r in rows),
        }

    def summary(self) -> dict[str, Any]:
        rows = self.list_entries(limit=1000)
        paper = [r for r in rows if r.get("dry_run")]
        live = [r for r in rows if not r.get("dry_run")]
        # Combined totals stay for older clients. Paper and live are never comparable.
        return {**self._summarize(rows), "live_tasks": len(live), "dry_run_tasks": len(paper),
                "live": self._summarize(live), "paper": self._summarize(paper)}

    def to_csv(self) -> str:
        rows = self.list_entries(limit=1000)
        fields = [
            "closed_at",
            "task_id",
            "symbol",
            "pool",
            "bins",
            "dry_run",
            "initial_sol",
            "final_sol",
            "fees_sol",
            "tx_costs_sol",
            "pnl_sol",
            "pnl_pct",
            "token_delta_pct",
            "rebalance_count",
            "duration_sec",
            "close_reason",
            "exit_cost_sol",
            "simulated",
            "strategy_id",
        ]
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow(r)
        return buf.getvalue()

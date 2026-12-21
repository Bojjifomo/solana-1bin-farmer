"""Trade journal for closed 1-bin Farmer tasks (JSONL storage, summary analytics, CSV export)."""
from __future__ import annotations

import csv
import io
import json
import time
from pathlib import Path
from typing import Any


class JournalStore:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "journal.jsonl"

    def record(self, entry: dict[str, Any]) -> dict[str, Any]:
        row = {
            "closed_at": int(time.time()),
            "schema_version": 2,
            **entry,
        }
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return row

    def list_entries(self, limit: int = 200) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        rows: list[dict[str, Any]] = []
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        rows.reverse()
        return rows[:limit]

    def summary(self) -> dict[str, Any]:
        rows = self.list_entries(limit=1000)
        if not rows:
            return {
                "total_tasks": 0,
                "win_rate_pct": 0.0,
                "total_pnl_sol": 0.0,
                "total_fees_sol": 0.0,
                "total_tx_costs_sol": 0.0,
                "avg_pnl_pct": 0.0,
                "total_rebalances": 0,
                "live_tasks": 0,
                "dry_run_tasks": 0,
            }
        wins = sum(1 for r in rows if float(r.get("pnl_sol") or 0) > 0)
        total_pnl = sum(float(r.get("pnl_sol") or 0) for r in rows)
        total_fees = sum(float(r.get("fees_sol") or 0) for r in rows)
        total_tx = sum(float(r.get("tx_costs_sol") or 0) for r in rows)
        avg_pct = sum(float(r.get("pnl_pct") or 0) for r in rows) / len(rows)
        total_reb = sum(int(r.get("rebalance_count") or 0) for r in rows)
        dry_count = sum(1 for r in rows if r.get("dry_run"))
        return {
            "total_tasks": len(rows),
            "win_rate_pct": round((wins / len(rows)) * 100.0, 1),
            "total_pnl_sol": round(total_pnl, 4),
            "total_fees_sol": round(total_fees, 4),
            "total_tx_costs_sol": round(total_tx, 5),
            "avg_pnl_pct": round(avg_pct, 2),
            "total_rebalances": total_reb,
            "live_tasks": len(rows) - dry_count,
            "dry_run_tasks": dry_count,
        }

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
        ]
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow(r)
        return buf.getvalue()

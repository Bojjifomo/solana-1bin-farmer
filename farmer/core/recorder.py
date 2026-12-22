"""Append-only observations. Forward returns are separate records dated when known."""
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

FIELDS = """
pool token_mint price_sol slot slot_end oldest_observation active_bin_id bin_step_bps
base_fee_pct onchain_base_fee_pct variable_fee_pct effective_fee_pct fee_source protocol_fee_pct
volatility_accumulator variable_fee_control decay_period filter_period bin0_sol_share_pct
support_wall_ratio air_pocket_risk depletion_risk active_tvl_sol bin_share_pct flow_symmetry
avg_swap_usd route_share buys_5m sells_5m toxicity_score source_gap_pct data_age_sec
vol_5m_usd vol_1h_usd confidence gate_notes tax_pct min_viable_sol modeled_net_ev_hr_pct
fixed_cost_sol rent_reserve_sol depth_verified sol_is_x
""".split()


class TapeRecorder:
    def __init__(self, data_dir):
        self.directory = Path(data_dir) / "tape"
        self.pending = {}
        self.lock = threading.Lock()
        self.capped = False

    def _prune(self, opts, today):
        """Keep the newest days inside both limits. Today's file is never deleted, only paused."""
        budget = max(1, float(opts.get("max_mb", 4096))) * 1_000_000
        keep_days = max(1, int(opts.get("retention_days", 14)))
        files = sorted(self.directory.glob("????-??-??.jsonl"), reverse=True)
        used = 0
        for index, path in enumerate(files):
            size = path.stat().st_size
            if path.stem != today and (index >= keep_days or used + size > budget):
                path.unlink()
                continue
            used += size
        self.capped = used >= budget

    def record(self, rows, cfg, now):
        opts = cfg.get("recorder", {})
        if os.getenv("FARMER_OFFLINE") == "1" or opts.get("enabled") is not True:
            return
        horizons = [int(h) for h in opts.get("markout_seconds", [60, 300, 900]) if 0 < h <= 86400]
        day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
        with self.lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._prune(opts, day)
            if self.capped:
                return
            with (self.directory / f"{day}.jsonl").open("a", encoding="utf-8") as stream:
                def emit(event):
                    stream.write(json.dumps({"v": 1, "ts": now, **event}, allow_nan=False) + "\n")

                for row in rows:
                    snapshot = {k: row.get(k) for k in FIELDS}
                    snapshot["bins"] = row["bins_depth"] if row.get("depth_verified") else None
                    emit({"kind": "snapshot", **snapshot})
                    price = row.get("price_sol")
                    pool = row["pool"]
                    if not price or not snapshot["depth_verified"]:
                        continue
                    waiting = self.pending.setdefault(pool, [])
                    for ts, mid, h in waiting:
                        if now >= ts + h:
                            emit(dict(kind="markout", pool=pool, token_mint=row["token_mint"],
                                      observation_ts=ts, horizon_sec=h, elapsed_sec=now-ts,
                                      return_bps=10000 * (price / mid - 1)))
                    self.pending[pool] = [r for r in waiting if now < r[0] + r[2]]
                    self.pending[pool].extend((now, price, h) for h in horizons)
            self.pending = {k: v for k, v in self.pending.items() if v and now - v[-1][0] < 86400}

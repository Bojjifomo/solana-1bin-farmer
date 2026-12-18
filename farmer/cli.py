"""CLI entrypoint for Solana 1-Bin Farmer (`python3 -m farmer web` | `scan`)."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .core.screener import ActiveBinScreener
from .core.settings import SettingsStore
from .web.server import create_server

ROOT_DIR = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def main(argv: list[str] | None = None) -> int:
    load_dotenv(ROOT_DIR / ".env")
    parser = argparse.ArgumentParser(prog="farmer", description="Solana 1-Bin Meteora DLMM Farmer")
    sub = parser.add_subparsers(dest="cmd")

    web_p = sub.add_parser("web", help="Run the 1-Bin Farmer web dashboard & daemon")
    web_p.add_argument("--host", default=os.environ.get("FARMER_HOST", "127.0.0.1"))
    web_p.add_argument("--port", type=int, default=int(os.environ.get("FARMER_PORT", "8877")))
    web_p.add_argument("--data-dir", default=str(ROOT_DIR / "data"))

    scan_p = sub.add_parser("scan", help="Run one Active-Bin screener pass and print top opportunities")
    scan_p.add_argument("--json", action="store_true", help="Output raw JSON")
    scan_p.add_argument("--onchain", action="store_true", help="Inspect on-chain active bin TVL via Node SDK")

    args = parser.parse_args(argv)
    cmd = args.cmd or "web"

    if cmd == "scan":
        cfg = SettingsStore(ROOT_DIR / "data").load()
        res = ActiveBinScreener().scan(cfg, inspect_onchain=bool(getattr(args, "onchain", False)))
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
            return 0
        print(f"Source: {res['source']} | Regime: {res['regime']}")
        for r in res["pools"][:10]:
            flag = "PASS" if r["passes_gates"] else "SKIP"
            print(
                f"[{flag}] {r['tier']:<4} {r['symbol']:<8} score={r['score']:5.1f} "
                f"ratio={r['fee_binstep_ratio']:.2f}x ({r['bin_step_bps']}bps/{r['base_fee_pct']:.2f}%) "
                f"y1h={r['est_yield_1h_pct']:5.1f}% activeTVL=${r['est_active_bin_tvl_usd']:,.0f}"
            )
        return 0

    host = getattr(args, "host", os.environ.get("FARMER_HOST", "127.0.0.1"))
    port = getattr(args, "port", int(os.environ.get("FARMER_PORT", "8877")))
    data_dir = Path(getattr(args, "data_dir", str(ROOT_DIR / "data")))

    server, runtime = create_server(host=host, port=port, data_dir=data_dir, start_daemon=True)
    print(f"Solana 1-Bin Farmer running on http://{host}:{port} (data: {data_dir})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        runtime.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

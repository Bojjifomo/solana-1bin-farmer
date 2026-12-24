"""Subprocess bridge to the Node Meteora DLMM 1-bin executor (`farmer_tx.mjs`)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

EXECUTOR_DIR = Path(__file__).resolve().parent.parent / "executor"
SCRIPT_PATH = EXECUTOR_DIR / "farmer_tx.mjs"


def scrub(text: object, limit: int = 240) -> str:
    """Short cause for the event log: no secrets, no link paths, no full wallets or signatures."""
    s = " ".join(str(text)[-4000:].split())
    s = re.sub(r"\[\s*(?:\d{1,3}\s*,\s*){31,}\d{1,3}\s*\]", "[hidden]", s)
    s = re.sub(r"(\w+://)(?:[^\s/@'\"]*@)?([^\s/:?#'\")]+)[^\s'\")]*", r"\1\2", s)
    s = re.sub(r"((?:api[-_]?key|key|token|secret|password|authorization|bearer)\"?\s*[=:\s]\s*\"?)[^\s\",&]+", r"\1[hidden]", s, flags=re.I)
    return re.sub(r"\b(?:0x)?[A-Za-z0-9]{32,}\b", lambda m: m.group()[:6] + "…", s)[-limit:]


def executor_ready() -> tuple[bool, str]:
    if not shutil.which("node"):
        return False, "node binary not found on PATH"
    if not SCRIPT_PATH.exists():
        return False, f"missing {SCRIPT_PATH}"
    if not (EXECUTOR_DIR / "node_modules" / "@meteora-ag" / "dlmm").exists():
        return False, "run `cd farmer/executor && npm install` to enable live Meteora SDK execution"
    return True, "ready"


def run_executor(args: list[str], timeout: int = 90) -> dict[str, Any]:
    if os.environ.get("FARMER_OFFLINE") == "1":
        return {"ok": False, "error": "Offline executor disabled"}
    ok, reason = executor_ready()
    if not ok:
        return {"ok": False, "error": reason}
    cmd = ["node", str(SCRIPT_PATH), *args]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(EXECUTOR_DIR),
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "confirmation_unknown", "cause": f"Executor timeout after {timeout}s"}
    except OSError:
        return {"ok": False, "error": "Executor unavailable"}

    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip().startswith("{")]
    if lines:
        try:
            result = json.loads(lines[-1])
            if isinstance(result, dict) and (not proc.returncode or not result.get("ok")):
                return result
        except json.JSONDecodeError:
            pass
    return {"ok": False, "error": "confirmation_unknown",
            "cause": f"Executor exit {proc.returncode}: {scrub(proc.stderr or 'no output')}"}


def inspect_active_bin(pool: str, radius: int = 3) -> dict[str, Any]:
    return run_executor(["--action", "inspect_active_bin", "--pool", pool, "--radius", str(radius)], timeout=25)


def wallet_status() -> dict[str, Any]:
    if os.environ.get("FARMER_OFFLINE") == "1":
        return {"ok": True, "configured": False, "pubkey": None, "balanceSol": 0.0, "offline": True}
    return run_executor(["--action", "wallet"], timeout=20)

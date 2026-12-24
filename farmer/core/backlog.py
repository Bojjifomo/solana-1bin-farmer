"""Today's backlog: every action, error and slow step, plus the operator's own notes.

One file, `data/backlog.json`, holds the current local day only. The first use on a new day replaces it.
Recording must never break the thing being recorded, so public recorders swallow their own failures.
Everything is redacted before it is kept, because the report is meant to be pasted into a chat.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import traceback
from collections import deque
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from .settings import atomic_write_text

MAX_ACTIONS, MAX_ISSUES, MAX_NOTES, MAX_STEPS, SAMPLES = 300, 100, 50, 80, 100
FLUSH_SEC = 5.0
REPORT_CHARS = 14_000
ROOT = Path(__file__).resolve().parents[2]
SECRET_ENV = re.compile(r"KEY|TOKEN|SECRET|RPC|PASS|KEYPAIR|CHAT_ID", re.I)
KNOWN_HOSTS = ("meteora.ag", "jup.ag", "dexscreener.com", "rugcheck.xyz")
# A step slower than this at p95 is reported as a bottleneck.
BUDGET_MS = {"loop.positions": 4000, "loop.arena": 10_000, "loop.scan": 45_000, "chain.read": 6000,
             "chain.position": 6000, "jupiter.quote": 3000, "meteora.pool": 3000, "http": 1500}


def redact(value: Any, limit: int = 400) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    for name, secret in os.environ.items():
        if SECRET_ENV.search(name) and len(secret) >= 6:
            text = text.replace(secret, f"[{name}]")
    text = re.sub(r"https?://[^\s\"'<>\\)]+", _short_url, text)
    text = re.sub(r"\b\d{6,}:[\w-]{30,}", "[bot token]", text)
    text = re.sub(r"(?i)((?:api[-_]?key|token|secret|password)\"?\s*[=:]\s*\"?)[^\s&\"',}]{6,}",
                  lambda m: m[0] if _is_address(m[0][len(m[1]):]) else m[1] + "[hidden]", text)
    text = re.sub(r"\[\s*\d{1,3}(?:\s*,\s*\d{1,3}){31,}\s*,?\s*\]?", "[key bytes]", text)
    # 64 or more base58 or hex characters: a private key or a signature. They cannot be told apart.
    text = re.sub(r"\b[0-9A-Za-z]{64,}\b", lambda m: f"[{m[0][:4]}.. {len(m[0])} chars]", text)
    text = text.replace(str(Path.home()), "~") if len(str(Path.home())) > 1 else text
    return text if len(text) <= limit else text[:limit - 2] + ".."


def _is_address(text: str) -> bool:
    return bool(re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", text))


def _short_url(match: re.Match) -> str:
    """RPC providers put keys in the path or the hostname, so only known public hosts keep theirs."""
    try:
        parts = urlsplit(match[0])
        host = parts.hostname or ""
    except ValueError:
        return "[url]"
    known = any(host == h or host.endswith("." + h) for h in KNOWN_HOSTS)
    return f"{host}{parts.path}" if known else "[url]"


def where(exc: BaseException) -> str:
    frames = traceback.extract_tb(exc.__traceback__)[-4:]
    return " > ".join(f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in frames)


def disk_commit() -> str:
    """The checked-out commit, read without running git."""
    try:
        head = (ROOT / ".git" / "HEAD").read_text().strip()
        if not head.startswith("ref: "):
            return head[:7]
        ref, loose = head[5:], ROOT / ".git" / head[5:]
        if loose.exists():
            return loose.read_text().strip()[:7]
        for line in (ROOT / ".git" / "packed-refs").read_text().splitlines():
            if line.endswith(" " + ref):
                return line[:7]
    except OSError:
        pass
    return "unknown"


class CodeWatch:
    """Notices when the Python files on disk are newer than the ones this process loaded."""

    def __init__(self, root: Path = ROOT / "farmer"):
        self.root = root
        self.started_at = time.time()
        self.commit = disk_commit()
        self._loaded = self._fingerprint()
        self._checked: tuple[float, bool] = (0.0, False)

    def _fingerprint(self) -> dict[str, tuple[int, int]]:
        return {str(p): (p.stat().st_mtime_ns, p.stat().st_size)
                for p in self.root.rglob("*.py") if "tests" not in p.parts and "node_modules" not in p.parts}

    def stale(self) -> bool:
        if time.monotonic() - self._checked[0] > 15 or not self._checked[0]:
            try:
                self._checked = (time.monotonic(), self._fingerprint() != self._loaded)
            except OSError:  # A pull is in progress.
                pass
        return self._checked[1]


class Backlog:
    def __init__(self, data_dir: Path, clock: Callable[[], float] = time.time):
        self.path = Path(data_dir) / "backlog.json"
        self._clock = clock
        self._lock = threading.RLock()
        self._flushed = 0.0
        self._reset(self._today())
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if saved["day"] == self.day:
                self.actions = deque(saved["actions"], MAX_ACTIONS)
                self.issues, self.notes, self.steps = dict(saved["issues"]), list(saved["notes"]), dict(saved["steps"])
                self.rehearsal = saved.get("rehearsal")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass  # Missing or damaged. One day of logs is not worth refusing to start.
        self._flush(force=True)  # Yesterday's file goes now, not at the first event.

    def _today(self) -> str:
        return time.strftime("%Y-%m-%d", time.localtime(self._clock()))

    def _reset(self, day: str) -> None:
        self.day = day
        self.actions: deque[dict[str, Any]] = deque(maxlen=MAX_ACTIONS)
        self.issues: dict[str, dict[str, Any]] = {}
        self.notes: list[dict[str, Any]] = []
        self.steps: dict[str, dict[str, Any]] = {}
        self.rehearsal: dict[str, Any] | None = None

    def _roll(self) -> None:
        today = self._today()
        if today != self.day:
            self._reset(today)
            self._flush(force=True)

    def _flush(self, force: bool = False) -> None:
        if not force and time.monotonic() - self._flushed < FLUSH_SEC:
            return
        self._flushed = time.monotonic()
        try:
            atomic_write_text(self.path, json.dumps({
                "day": self.day, "actions": list(self.actions), "issues": self.issues, "notes": self.notes,
                "steps": self.steps, "rehearsal": self.rehearsal}, ensure_ascii=False))
        except OSError:
            pass

    def flush(self) -> None:
        with self._lock:
            self._flush(force=True)

    # ---- recording -----------------------------------------------------
    def action(self, area: str, msg: Any) -> None:
        try:
            with self._lock:
                self._roll()
                self.actions.append({"ts": round(self._clock(), 1), "area": area, "msg": redact(msg, 300)})
                self._flush()
        except Exception:
            pass

    def issue(self, area: str, msg: Any, *, level: str = "error", detail: Any = "") -> None:
        """Repeats of the same problem raise a counter instead of adding rows."""
        try:
            text, now = redact(msg, 300), round(self._clock(), 1)
            key = f"{area}|{re.sub(r'[0-9]+(?:[.][0-9]+)?', '#', text)}"
            with self._lock:
                self._roll()
                known = self.issues.get(key)
                if known:
                    known.update(count=known["count"] + 1, last=now, msg=text, detail=redact(detail) or known["detail"])
                    self._flush()
                    return
                if len(self.issues) >= MAX_ISSUES:
                    del self.issues[min(self.issues, key=lambda k: self.issues[k]["last"])]
                self.issues[key] = {"area": area, "level": level, "msg": text, "detail": redact(detail),
                                    "count": 1, "first": now, "last": now}
                self._flush(force=True)
        except Exception:
            pass

    def failure(self, area: str, exc: BaseException) -> None:
        self.issue(area, f"{type(exc).__name__}: {exc}", detail=where(exc))

    def step(self, name: str, ms: float, ok: bool = True) -> None:
        try:
            with self._lock:
                self._roll()
                if name not in self.steps and len(self.steps) >= MAX_STEPS:
                    return
                s = self.steps.setdefault(name, {"n": 0, "failed": 0, "max_ms": 0, "last": 0, "recent": []})
                s["n"] += 1
                s["failed"] += not ok
                s["max_ms"] = max(s["max_ms"], round(ms))
                s["last"] = round(self._clock(), 1)
                s["recent"] = [*s["recent"], round(ms)][-SAMPLES:]
                self._flush()
        except Exception:
            pass

    def timed(self, name: str, fn: Callable, *args: Any, **kwargs: Any) -> Any:
        """Run `fn` and time it. Its result and its exceptions pass through untouched."""
        started = time.monotonic()
        try:
            result = fn(*args, **kwargs)
        except Exception as exc:
            self.step(name, 1000 * (time.monotonic() - started), ok=False)
            self.failure(name, exc)
            raise
        failed = isinstance(result, dict) and result.get("ok") is False
        self.step(name, 1000 * (time.monotonic() - started), ok=not failed)
        if failed:
            self.issue(name, result.get("error") or "Failed without a reason")
        return result

    def watch(self, name: str, fn: Callable) -> Callable:
        return lambda *args, **kwargs: self.timed(name, fn, *args, **kwargs)

    def note(self, text: str, view: str = "") -> dict[str, Any]:
        clean = redact(str(text).strip(), 2000)
        if not clean:
            raise ValueError("Write what went wrong first")
        with self._lock:
            self._roll()
            entry = {"ts": round(self._clock(), 1), "text": clean, "view": redact(view, 30)}
            self.notes = [*self.notes, entry][-MAX_NOTES:]
            self._flush(force=True)
            return entry

    def set_rehearsal(self, result: dict[str, Any]) -> None:
        with self._lock:
            self._roll()
            self.rehearsal = {**result, "steps": [{**s, "detail": redact(s["detail"], 300)} for s in result["steps"]]}
            self._flush(force=True)

    # ---- reading -------------------------------------------------------
    def findings(self) -> list[str]:
        """Plain statements about what is slow or failing, worst first."""
        out = []
        for name, s in self.steps.items():
            if s["failed"] and (s["n"] >= 5 and s["failed"] / s["n"] >= 0.2 or name.startswith("live.")):
                out.append((0, f"{name} failed {s['failed']} of {s['n']} times today."))
            budget = BUDGET_MS.get(name) or (BUDGET_MS["http"] if name.startswith("GET ") else None)
            slow = p95(s["recent"])
            if budget and s["n"] >= 5 and slow > budget:
                out.append((1, f"{name} is slow: 1 in 20 runs takes over {slow / 1000:.1f}s. The limit is {budget / 1000:.1f}s."))
        return [text for _, text in sorted(out)]

    def view(self) -> dict[str, Any]:
        with self._lock:
            self._roll()
            steps = [{"name": k, "n": s["n"], "failed": s["failed"], "p50_ms": pct(s["recent"], 0.5),
                      "p95_ms": p95(s["recent"]), "max_ms": s["max_ms"], "last": s["last"]}
                     for k, s in sorted(self.steps.items())]
            return {"day": self.day, "notes": self.notes[::-1], "findings": self.findings(), "steps": steps,
                    "issues": sorted((dict(i) for i in self.issues.values()), key=lambda i: -i["last"]),
                    "actions": list(self.actions)[::-1], "rehearsal": self.rehearsal}

    def report(self, context: dict[str, Any], extra_findings: list[str] = ()) -> str:
        """Markdown to paste into a chat. Notes and errors always fit; the action list takes what is left."""
        v = self.view()

        def at(ts: float) -> str:
            return time.strftime("%H:%M:%S", time.localtime(ts))

        lines = [f"# 1-Bin Farmer backlog {v['day']} (made {at(self._clock())} {time.strftime('%Z')})", "", "## App"]
        lines += [f"- {k}: {redact(value, 900)}" for k, value in context.items()]
        lines += ["", "## Notes from the operator"]
        lines += [f"- {at(n['ts'])} [{n['view'] or '-'}] {n['text']}" for n in v["notes"][:15]] or ["- none"]
        lines += ["", "## Findings"] + ([f"- {f}" for f in [*extra_findings, *v["findings"]]] or ["- none"])
        lines += ["", "## Errors (repeats are counted)"]
        lines += [f"- {i['level'].upper()} {i['area']} x{i['count']} {at(i['first'])} to {at(i['last'])}: {i['msg']}"
                  + (f" | {i['detail']}" if i["detail"] else "") for i in v["issues"][:25]] or ["- none"]
        if v["rehearsal"]:
            r = v["rehearsal"]
            lines += ["", f"## Live rehearsal {at(r['ts'])} (nothing was signed or sent)"]
            lines += [f"- {s['status'].upper()} {s['name']} {s['ms']}ms: {s['detail']}" for s in r["steps"]]
        lines += ["", "## Timings (runs, failed, median ms, p95 ms, max ms)"]
        lines += [f"- {s['name']}: {s['n']}, {s['failed']}, {s['p50_ms']}, {s['p95_ms']}, {s['max_ms']}"
                  for s in sorted(v["steps"], key=lambda s: -s["p95_ms"])[:25]]
        lines += ["", "## Activity, newest first"]
        size = sum(len(x) + 1 for x in lines)
        for a in v["actions"]:
            line = f"- {at(a['ts'])} {a['area']}: {a['msg']}"
            size += len(line) + 1
            if size > REPORT_CHARS:
                lines.append("- older activity left out")
                break
            lines.append(line)
        return "\n".join(lines) + "\n"


def pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))] if ordered else 0


def p95(values: list[float]) -> float:
    return pct(values, 0.95)

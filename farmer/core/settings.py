"""Persistent settings overlay on top of config.json (stored in data/settings.json)."""
from __future__ import annotations

import copy
import json
import math
import os
import threading
import time
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
DEFAULT_CONFIG_PATH = ROOT_DIR / "config.json"

LIMIT_RULES = {
    "take_profit_pct": (lambda v: v > 0, "must be above 0"),
    "stop_loss_pct": (lambda v: -100 < v < 0, "must be between -100 and 0"),
    "trailing_stop_trigger_pct": (lambda v: v > 0, "must be above 0"),
    "trailing_stop_drop_pct": (lambda v: v > 0, "must be above 0"),
}


class SettingsError(ValueError):
    """Settings on disk cannot be trusted, or an update is invalid."""


def deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (overlay or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def atomic_write_text(path: Path, text: str) -> None:
    """Write, fsync and rename, so a crash leaves either the old or the new file."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def clean_limits(limits: dict[str, Any] | None) -> dict[str, float | None]:
    """Validate TP/SL/TSL values. Blank and zero mean disabled, NaN and infinity are refused."""
    out: dict[str, float | None] = {}
    for key, (valid, message) in LIMIT_RULES.items():
        if key not in (limits or {}):
            continue
        raw = limits[key]
        if raw is None or raw == "":
            out[key] = None
            continue
        try:
            value = math.nan if isinstance(raw, bool) else float(raw)
        except (TypeError, ValueError):
            value = math.nan
        if not math.isfinite(value):
            raise ValueError(f"{key} must be a finite number")
        if value and not valid(value):
            raise ValueError(f"{key} {message}")
        out[key] = value or None
    return out


def _reject_constant(name: str) -> None:
    raise ValueError(f"non-finite number {name}")


def _check_shape(base: Any, overlay: dict[str, Any], strict: bool, path: str = "") -> None:
    """Sections must stay sections. Updates also have to keep each value's type."""
    for key, value in overlay.items():
        name, known = f"{path}{key}", base.get(key) if isinstance(base, dict) else None
        if isinstance(known, dict) != isinstance(value, dict) and known is not None:
            raise SettingsError(f"{name} has the wrong type")
        if isinstance(value, dict):
            _check_shape(known or {}, value, strict, f"{name}.")
        elif isinstance(value, float) and not math.isfinite(value):
            raise SettingsError(f"{name} must be finite")
        elif strict and known is not None and value is not None:
            number = (int, float)
            if (isinstance(known, bool) != isinstance(value, bool)
                    or isinstance(known, number) != isinstance(value, number)
                    or isinstance(known, (str, list)) and not isinstance(value, type(known))):
                raise SettingsError(f"{name} has the wrong type")


class SettingsStore:
    def __init__(self, data_dir: Path, config_path: Path = DEFAULT_CONFIG_PATH):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = Path(config_path)
        self.overlay_path = self.data_dir / "settings.json"
        self._lock = threading.RLock()
        self._last_good: dict[str, Any] | None = None
        self.error: str | None = None

    def base_config(self) -> dict[str, Any]:
        if self.config_path.exists():
            return json.loads(self.config_path.read_text(encoding="utf-8"))
        return {}

    def overlay(self) -> dict[str, Any]:
        """Read the saved overlay. Raises SettingsError rather than guessing."""
        with self._lock:
            try:
                text = self.overlay_path.read_text(encoding="utf-8")
            except FileNotFoundError:
                return {}
            except (OSError, UnicodeDecodeError) as exc:
                raise SettingsError("settings.json is unreadable") from exc
            try:
                data = json.loads(text, parse_constant=_reject_constant)
            except ValueError as exc:
                raise SettingsError("settings.json is corrupt") from exc
            if not isinstance(data, dict):
                raise SettingsError("settings.json is corrupt")
            _check_shape(self.base_config(), data, strict=False)
            return data

    def load(self) -> dict[str, Any]:
        """Never raises for a corrupt overlay: open tasks still need their stop-loss polling.

        It fails closed instead. The last good values (or shipped defaults) are used with every
        source of new risk switched off, and `error` blocks updates and live opens until reset.
        """
        with self._lock:
            try:
                merged = deep_merge(self.base_config(), self.overlay())
            except SettingsError as exc:
                self.error = str(exc)
                safe = copy.deepcopy(self._last_good) if self._last_good else self.base_config()
                return deep_merge(safe, {"auto_spawn": {"enabled": False, "dry_run": True},
                                         "arena": {"enabled": False}})
            self.error = None
            self._last_good = merged
            return copy.deepcopy(merged)

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            overlay = self.overlay()
            _check_shape(self.base_config(), patch, strict=True)
            limits = (patch.get("farmer") or {}).get("default_limits")
            if limits is not None:
                patch = deep_merge(patch, {"farmer": {"default_limits": clean_limits(limits)}})
            merged = deep_merge(overlay, patch)
            atomic_write_text(self.overlay_path, json.dumps(merged, indent=2, allow_nan=False))
            return self.load()

    def reset(self) -> dict[str, Any]:
        with self._lock:
            if self.overlay_path.exists():
                try:
                    self.overlay()
                    self.overlay_path.unlink()
                except SettingsError:
                    # Keep the damaged file for inspection instead of destroying it.
                    self.overlay_path.replace(self.data_dir / f"settings.corrupt-{int(time.time())}.json")
            return self.load()

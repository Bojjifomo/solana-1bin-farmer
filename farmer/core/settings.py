"""Persistent settings overlay on top of config.json (stored in data/settings.json)."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
DEFAULT_CONFIG_PATH = ROOT_DIR / "config.json"


def deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (overlay or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


class SettingsStore:
    def __init__(self, data_dir: Path, config_path: Path = DEFAULT_CONFIG_PATH):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = Path(config_path)
        self.overlay_path = self.data_dir / "settings.json"

    def base_config(self) -> dict[str, Any]:
        if self.config_path.exists():
            return json.loads(self.config_path.read_text(encoding="utf-8"))
        return {}

    def overlay(self) -> dict[str, Any]:
        if self.overlay_path.exists():
            try:
                return json.loads(self.overlay_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                return {}
        return {}

    def load(self) -> dict[str, Any]:
        return deep_merge(self.base_config(), self.overlay())

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        merged_overlay = deep_merge(self.overlay(), patch)
        self.overlay_path.write_text(json.dumps(merged_overlay, indent=2), encoding="utf-8")
        return self.load()

    def reset(self) -> dict[str, Any]:
        if self.overlay_path.exists():
            self.overlay_path.unlink()
        return self.load()

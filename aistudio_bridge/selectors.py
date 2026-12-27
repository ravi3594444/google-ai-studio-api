"""Selector configuration loader with optional user override merging."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

BUNDLED_SELECTORS_PATH = Path(__file__).resolve().parent / "selectors.json"
DEFAULT_OVERRIDE_PATH = Path.home() / ".aistudio-bridge" / "selectors.override.json"


def _deep_merge_selectors(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if key == "selectors" and isinstance(value, dict) and isinstance(merged.get("selectors"), dict):
            for sel_name, sel_val in value.items():
                if isinstance(sel_val, list):
                    existing = merged["selectors"].get(sel_name, [])
                    combined = list(sel_val)
                    if isinstance(existing, list):
                        for item in existing:
                            if item not in combined:
                                combined.append(item)
                    merged["selectors"][sel_name] = combined
                else:
                    merged["selectors"][sel_name] = sel_val
        else:
            merged[key] = value
    return merged


def load_selectors(override_path: Path | None = None) -> dict[str, Any]:
    base = json.loads(BUNDLED_SELECTORS_PATH.read_text(encoding="utf-8"))
    target = override_path if override_path is not None else DEFAULT_OVERRIDE_PATH
    if target.is_file():
        override = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(override, dict):
            return _deep_merge_selectors(base, override)
    return base

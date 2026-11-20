#!/usr/bin/env python3
"""0DTE v2: delta-based short strangles on NIFTY and SENSEX expiry days.

Loads your exported v32 or v38 settings unchanged, so this file and the JSON files stay in step.
"""
from __future__ import annotations

import json
from pathlib import Path

NAME = "0DTE v2"
PARAMETERS = {"version": "v38"}
VERSIONS = {"v32": "0dte-v2_v32.strategy.json", "v38": "0dte-v2_v38.strategy.json"}


def build_strategy(version: str = "v38") -> dict:
    if version not in VERSIONS:
        raise ValueError(f"version must be one of {', '.join(VERSIONS)}")
    path = Path(__file__).resolve().parents[1] / "json" / VERSIONS[version]
    return json.loads(path.read_text(encoding="utf-8"))["strategy"]

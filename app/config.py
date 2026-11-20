"""Project paths, instrument rules and non-secret settings.

Paths are read from the environment on every call so tests can point the app at a
temporary folder. The app never creates market data: it only reads what is in data/.
"""
from __future__ import annotations

import json
import os
import threading
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Percent of traded value, per side, as supplied by the user.
DEFAULT_COST_RATES: Dict[str, Dict[str, float]] = {
    "equity_delivery": {"buy": 0.118800, "sell": 0.103800},
    "futures": {"buy": 0.004525, "sell": 0.054685},
    "options": {"buy": 0.072130, "sell": 0.192130},
}

DEFAULT_SETTINGS: Dict[str, Any] = {
    "cost_rates": DEFAULT_COST_RATES,
    "forward": {"broker": "upstox"},
}

_settings_lock = threading.Lock()


def data_dir() -> Path:
    return Path(os.environ.get("QT_DATA_DIR", PROJECT_ROOT / "data"))


def runtime_dir() -> Path:
    path = Path(os.environ.get("QT_RUNTIME_DIR", PROJECT_ROOT / "runtime"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def cache_dir() -> Path:
    path = runtime_dir() / "cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def results_dir() -> Path:
    path = runtime_dir() / "results"
    path.mkdir(parents=True, exist_ok=True)
    return path


def strategies_dir() -> Path:
    return Path(os.environ.get("QT_STRATEGIES_DIR", PROJECT_ROOT / "strategies"))


def instruments() -> Dict[str, dict]:
    with open(PROJECT_ROOT / "config" / "instruments.json", encoding="utf-8") as fh:
        return json.load(fh)


def dated_value(table: list, when) -> Any:
    """Value of a [[start_date, value], ...] table on a given date."""
    day = str(when)[:10]
    value = table[0][1]
    for start, item in table:
        if day >= start:
            value = item
    return value


def _us_summer_time(day) -> bool:
    """US daylight saving: second Sunday of March to first Sunday of November. MCX hours follow it."""
    when = date.fromisoformat(str(day)[:10])
    march, november = date(when.year, 3, 1), date(when.year, 11, 1)
    starts = march + timedelta(days=(6 - march.weekday()) % 7 + 7)
    ends = november + timedelta(days=(6 - november.weekday()) % 7)
    return starts <= when < ends


def session_open(symbol: str) -> str:
    return instruments()[symbol]["session_open"]


def last_bar(symbol: str, day) -> str:
    """Start time of the last regular one-minute bar on a day."""
    item = instruments()[symbol]
    if item.get("session_rule") == "mcx":
        return "23:29" if _us_summer_time(day) else "23:54"
    return dated_value(item["last_bar"], day)


def expiry_close(symbol: str, day) -> str:
    """Time at which options of this instrument expire on their expiry day."""
    item = instruments()[symbol]
    if item.get("session_rule") == "mcx":
        return "23:30" if _us_summer_time(day) else "23:55"
    return dated_value(item["expiry_close"], day)


def lot_size(symbol: str, expiry) -> int:
    return int(dated_value(instruments()[symbol]["lot_sizes"], expiry))


def _settings_path() -> Path:
    return runtime_dir() / "settings.json"


def _merge(base: dict, extra: dict) -> dict:
    out = deepcopy(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_settings() -> Dict[str, Any]:
    path = _settings_path()
    stored: Dict[str, Any] = {}
    if path.exists():
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            stored = {}
    return _merge(DEFAULT_SETTINGS, stored)


def save_settings(update: Dict[str, Any]) -> Dict[str, Any]:
    with _settings_lock:
        merged = _merge(load_settings(), update)
        path = _settings_path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(merged, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    return merged


def today_iso() -> str:
    return date.today().isoformat()

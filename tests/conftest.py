"""Test fixtures. Candles here are synthetic, exist only in pytest temp folders and are never
written to the project's data/ folder."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import black76  # noqa: E402


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    data, runtime = tmp_path / "data", tmp_path / "runtime"
    (data / "options").mkdir(parents=True)
    (data / "spot").mkdir(parents=True)
    runtime.mkdir()
    monkeypatch.setenv("QT_DATA_DIR", str(data))
    monkeypatch.setenv("QT_RUNTIME_DIR", str(runtime))
    return tmp_path


def session(day: str, last: str = "15:29") -> pd.DatetimeIndex:
    return pd.date_range(f"{day} 09:15", f"{day} {last}", freq="min")


def write_bars(root: Path, symbol: str, options: pd.DataFrame, spot: pd.DataFrame, name: str = "part") -> None:
    (root / "data" / "options" / symbol).mkdir(parents=True, exist_ok=True)
    (root / "data" / "spot" / symbol).mkdir(parents=True, exist_ok=True)
    options.to_parquet(root / "data" / "options" / symbol / f"{name}.parquet", index=False)
    spot.to_parquet(root / "data" / "spot" / symbol / f"{name}.parquet", index=False)


def flat_market(day="2026-03-03", expiry=None, strikes=(24800, 24900, 25000, 25100, 25200), spot_level=25000.0, premium=None):
    """Constant prices: one bar per contract per minute. Tests then edit single bars."""
    expiry = expiry or day
    minutes = session(day)
    rows = []
    for strike in strikes:
        for kind in ("CE", "PE"):
            otm = (strike - spot_level) if kind == "CE" else (spot_level - strike)
            price = (premium or {}).get((strike, kind), max(100.0 - 0.4 * max(otm, 0.0), 5.0) + max(-otm, 0.0))
            rows.append(pd.DataFrame({"ts": minutes, "expiry": pd.Timestamp(expiry), "strike": strike, "opt_type": kind,
                                      "open": price, "high": price, "low": price, "close": price}))
    spot = pd.DataFrame({"ts": minutes, "open": spot_level, "high": spot_level, "low": spot_level, "close": spot_level})
    return pd.concat(rows, ignore_index=True), spot


def random_market(seed: int, days, expiry: str, strikes=None, vol=0.16, gap_rate=0.03):
    """Geometric random walk priced with Black-76, with random missing bars and intrabar spikes."""
    rng = np.random.default_rng(seed)
    all_minutes = pd.DatetimeIndex(np.concatenate([session(d).to_numpy() for d in days]))
    steps = rng.normal(0, vol / np.sqrt(252 * 375), len(all_minutes))
    forward = 25000.0 * np.exp(np.cumsum(steps))
    strikes = np.arange(24000, 26001, 50) if strikes is None else np.asarray(strikes)
    expiry_close = pd.Timestamp(f"{expiry} 15:30")
    years = np.maximum((expiry_close - (all_minutes + pd.Timedelta(minutes=1))).total_seconds().to_numpy(), 30) / (365 * 86400)
    frames = []
    for kind in ("CE", "PE"):
        close = black76.price(forward[:, None], strikes[None, :], years[:, None], vol, kind == "CE")
        close = np.maximum(np.round(close / 0.05) * 0.05, 0.05)
        opened = np.maximum(np.round(np.vstack([close[0], close[:-1]]) / 0.05) * 0.05, 0.05)
        spike = 1 + rng.exponential(0.04, close.shape)
        dip = 1 - np.minimum(rng.exponential(0.03, close.shape), 0.5)
        high = np.round(np.maximum(opened, close) * spike, 2)
        low = np.maximum(np.round(np.minimum(opened, close) * dip, 2), 0.05)
        keep = rng.random(close.shape) > gap_rate
        m, s = np.nonzero(keep)
        frames.append(pd.DataFrame({"ts": all_minutes[m], "expiry": pd.Timestamp(expiry), "strike": strikes[s], "opt_type": kind,
                                    "open": opened[m, s], "high": high[m, s], "low": low[m, s], "close": close[m, s]}))
    spot = pd.DataFrame({"ts": all_minutes, "open": forward, "high": forward, "low": forward, "close": forward})
    return pd.concat(frames, ignore_index=True), spot


def base_strategy(**changes) -> dict:
    strategy = {
        "name": "test", "underlying": "NIFTY", "data_source": "nifty", "capital": 1_000_000.0,
        "expiry": {"which": "current_week"}, "entry_days": {"dte": [0]},
        "schedule": [{"start": "09:20", "end": "09:20", "every_min": 1}],
        "legs": {"preset": "custom", "list": [
            {"action": "SELL", "type": "CE", "lots": 1, "strike": {"rule": "atm_offset", "n": 0}},
            {"action": "SELL", "type": "PE", "lots": 1, "strike": {"rule": "atm_offset", "n": 0}}]},
        "stop": {"mode": "none"}, "target": {"mode": "none"}, "exit": {"hold": "to_expiry"},
        "daily_limit": {"max_loss_pct": None}, "costs": {"slippage_pct": 0.0, "slippage_min_points": 0.0},
        "fill_buffer_min": 5, "lots_per_entry": 1,
    }
    strategy.update(changes)
    return strategy

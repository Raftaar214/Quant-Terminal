"""Transaction costs and slippage. All functions accept scalars or NumPy arrays."""
from __future__ import annotations

from typing import Dict, Mapping

import numpy as np

from .config import DEFAULT_COST_RATES

SEGMENTS = ("equity_delivery", "futures", "options")


def validate_rates(rates: Mapping[str, Mapping[str, float]]) -> Dict[str, Dict[str, float]]:
    """Return clean rates, or raise ValueError naming the bad field."""
    clean: Dict[str, Dict[str, float]] = {}
    for segment in SEGMENTS:
        given = rates.get(segment, DEFAULT_COST_RATES[segment])
        clean[segment] = {}
        for side in ("buy", "sell"):
            value = given.get(side, DEFAULT_COST_RATES[segment][side])
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise ValueError(f"{segment} {side} cost must be a number") from None
            if not np.isfinite(number) or number < 0 or number >= 100:
                raise ValueError(f"{segment} {side} cost must be between 0 and 100 percent")
            clean[segment][side] = number
    return clean


def order_cost(price, qty, is_buy, segment: str = "options", rates=None):
    """Rupee cost of orders: traded value x the side's percentage rate."""
    table = rates or DEFAULT_COST_RATES
    if segment not in table:
        raise ValueError(f"Unknown cost segment: {segment}")
    buy, sell = table[segment]["buy"] / 100.0, table[segment]["sell"] / 100.0
    return np.asarray(price, dtype=float) * np.asarray(qty, dtype=float) * np.where(is_buy, buy, sell)


def slipped(price, is_buy, pct: float, min_points: float):
    """Fill price after slippage against the trade. A sell can never fill below zero."""
    px = np.asarray(price, dtype=float)
    slip = np.maximum(px * pct / 100.0, min_points)
    return np.where(is_buy, px + slip, np.maximum(px - slip, 0.0))

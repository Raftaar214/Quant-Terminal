"""Common broker types."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np


class BrokerError(Exception):
    """A temporary or data problem at the broker."""


class AuthError(BrokerError):
    """Credentials are missing, wrong or expired."""


@dataclass
class Chain:
    symbol: str
    expiry: str
    spot: float
    strikes: np.ndarray    # ascending
    ce: np.ndarray         # last traded price, NaN if unavailable
    pe: np.ndarray


@dataclass
class Instruments:
    """Feed keys for one expiry."""
    symbol: str
    expiry: str
    spot_key: str
    contracts: Dict[Tuple[float, str], str]   # (strike, CE or PE) to feed key


class Broker:
    label = "Broker"

    def instruments(self, symbol: str, expiry: str) -> Instruments:
        raise NotImplementedError

    def tick_feed(self, on_ticks: Callable, on_status: Callable):
        raise NotImplementedError


    def test_connection(self) -> str:
        raise NotImplementedError

    def expiries(self, symbol: str) -> List[str]:
        raise NotImplementedError

    def chain(self, symbol: str, expiry: str) -> Chain:
        raise NotImplementedError

    def quotes(self, keys: List[str]) -> Dict[str, Dict[str, Optional[float]]]:
        """Best bid, best ask and last price for instrument keys from the instrument file."""
        raise BrokerError(f"{self.label} does not provide bid and ask")

    def intraday_candles(self, key: str, day: str) -> List[dict]:
        """Today's one-minute candles of one instrument so far, oldest first: {"t": "HH:MM", "o", "h", "l", "c", "v"}."""
        raise BrokerError(f"{self.label} does not provide intraday candles")

    def close(self) -> None:
        pass


IST = timezone(timedelta(hours=5, minutes=30))


def parse_candles(rows, day: str) -> List[dict]:
    """Broker candle rows [timestamp, open, high, low, close, volume, ...] to one-minute candles of `day` (IST), oldest
    first. Rows of other days, bad rows and repeated minutes are dropped."""
    out: Dict[str, dict] = {}
    for row in rows or []:
        try:
            stamp = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
            if stamp.tzinfo is not None:
                stamp = stamp.astimezone(IST)
            o, h, l, c = (float(x) for x in row[1:5])
            volume = float(row[5]) if len(row) > 5 and row[5] is not None else 0.0
        except (TypeError, ValueError, IndexError):
            continue
        if stamp.date().isoformat() != day or not (o > 0 and h > 0 and l > 0 and c > 0) or h < l:
            continue
        label = stamp.strftime("%H:%M")
        out[label] = {"t": label, "o": o, "h": h, "l": l, "c": c, "v": max(volume, 0.0)}
    return [out[t] for t in sorted(out)]


def clean_price(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float("nan")
    return number if number > 0 else float("nan")

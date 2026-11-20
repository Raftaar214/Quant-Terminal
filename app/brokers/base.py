"""Common broker types."""
from __future__ import annotations

from dataclasses import dataclass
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

    def close(self) -> None:
        pass


def clean_price(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float("nan")
    return number if number > 0 else float("nan")

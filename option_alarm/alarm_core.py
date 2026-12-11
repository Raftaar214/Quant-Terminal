"""The option alarm's arithmetic, as set by Shubham (weekly expiry day, NIFTY weekly contract expiring that day).

Minutes are minutes after midnight, IST, and name the one-minute candle that STARTS then (09:15 = the 09:15:00-09:15:59
candle), the same as the NIFTY_GIFT_SYNTH file.

  time value   = call + put - |synthetic - strike|, synthetic = strike + call - put   (= 2 x the cheaper leg)
  morning      = median of the time values 09:15 .. 09:19 (at least 3 readings)
  value now    = median of the last five time values, counted from 09:20 (at least 3 readings)
  minutes left = 15:30 - now  (368 at 09:22, 31 at 14:59)
  ratio        = value now / morning x sqrt(373 / minutes left), shown 09:22 .. 14:59; alarm when it first reaches 1.5
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import median
from typing import Dict, Optional, Tuple

OPEN = 9 * 60 + 15                         # 09:15
MORNING = tuple(range(OPEN, OPEN + 5))     # 09:15 .. 09:19
NOW_FROM = OPEN + 5                        # 09:20, value now counts readings from here
FIRST = 9 * 60 + 22                        # 09:22, first ratio
LAST = 14 * 60 + 59                        # 14:59, last ratio
CLOSE = 15 * 60 + 30                       # 15:30
BASE_MINUTES = 373
LIMIT = 1.5
MIN_READINGS = 3


def hhmm(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def ratio_text(value: float, places: int = 2) -> str:
    """The ratio written with normal rounding, except that a ratio under 1.5 never reads 1.50: 1.4951 is written 1.49,
    because the alarm (value >= 1.5) does not sound for it."""
    text = f"{value:.{places}f}"
    if value < LIMIT and float(text) >= LIMIT:
        text = f"{LIMIT - 10 ** -places:.{places}f}"
    return text


def pick_atm(ce: Dict[float, float], pe: Dict[float, float]) -> Optional[Tuple[float, float, float]]:
    """The strike where call and put are closest (both priced), as in the NIFTY_GIFT_SYNTH file. Ties: the lower strike."""
    both = sorted(s for s in ce if s in pe and ce[s] is not None and pe[s] is not None)
    if not both:
        return None
    strike = min(both, key=lambda s: abs(ce[s] - pe[s]))
    return strike, ce[strike], pe[strike]


def time_value(strike: float, ce: float, pe: float) -> float:
    synthetic = strike + ce - pe
    return ce + pe - abs(synthetic - strike)


@dataclass(frozen=True)
class Reading:
    minute: int
    strike: float
    ce: float
    pe: float
    tv: float


@dataclass(frozen=True)
class Hit:
    minute: int
    ratio: float
    value_now: float
    left: int


class Day:
    """The readings of one expiry day and every number worked out from them."""

    def __init__(self) -> None:
        self.readings: Dict[int, Reading] = {}

    def add(self, minute: int, strike: float, ce: float, pe: float) -> Reading:
        reading = Reading(minute, float(strike), float(ce), float(pe), time_value(float(strike), float(ce), float(pe)))
        self.readings[minute] = reading
        return reading

    def morning_count(self) -> int:
        return sum(m in self.readings for m in MORNING)

    def morning(self) -> Optional[float]:
        values = [self.readings[m].tv for m in MORNING if m in self.readings]
        return median(values) if len(values) >= MIN_READINGS else None

    def value_now(self, minute: int) -> Optional[float]:
        values = [self.readings[m].tv for m in range(max(NOW_FROM, minute - 4), minute + 1) if m in self.readings]
        return median(values) if len(values) >= MIN_READINGS else None

    @staticmethod
    def minutes_left(minute: int) -> int:
        return CLOSE - minute

    def ratio(self, minute: int) -> Optional[float]:
        if not FIRST <= minute <= LAST:
            return None
        morning, now = self.morning(), self.value_now(minute)
        if morning is None or now is None or morning <= 0:
            return None
        return now / morning * math.sqrt(BASE_MINUTES / self.minutes_left(minute))

    def ratios(self, upto: int = LAST) -> Dict[int, float]:
        out = {}
        for minute in range(FIRST, min(upto, LAST) + 1):
            if minute in self.readings:
                value = self.ratio(minute)
                if value is not None:
                    out[minute] = value
        return out

    def first_hit(self, upto: int = LAST) -> Optional[Hit]:
        for minute, value in self.ratios(upto).items():
            if value >= LIMIT:
                return Hit(minute, value, self.value_now(minute), self.minutes_left(minute))
        return None

    def highest(self, upto: int = LAST) -> Optional[Tuple[int, float]]:
        values = self.ratios(upto)
        if not values:
            return None
        minute = max(values, key=lambda m: (values[m], -m))
        return minute, values[minute]

"""Bar-by-bar entry logic shared by backtests and live paper trading.

A decider only ever sees the bar that has just closed, so it cannot look ahead. The same class
runs on historical minute bars and on minute bars built from live ticks.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import List, Optional

import numpy as np

from .strategy_spec import OrbSpec, PremiumTriggerSpec, StrategySpec, StrikeRule, to_minutes


@dataclass
class LegOrder:
    action: str
    kind: str          # CE, PE or FUT
    strike: float
    lots: float


@dataclass
class Enter:
    legs: List[LegOrder]
    stop_multiple: Optional[float] = None


@dataclass
class ExitAll:
    reason: str


class Bar:
    """What a decider may read at the close of one minute."""
    time: str
    minute: int
    spot: float
    spot_high: float
    spot_low: float
    forward: float
    atm: float
    step: float
    straddle: float
    atm_iv: float

    def last(self, kind: str, strike: float) -> float:
        raise NotImplementedError

    def high(self, kind: str, strike: float) -> float:
        raise NotImplementedError

    def delta(self, kind: str, strike: float) -> float:
        raise NotImplementedError

    def select(self, kind: str, rule: StrikeRule) -> Optional[float]:
        raise NotImplementedError


@dataclass
class DayInfo:
    day: str
    symbol: str
    expiry: str
    dte: int
    lot_size: float
    weekday: int = field(init=False)

    def __post_init__(self):
        self.weekday = date.fromisoformat(self.day).weekday()


class Decider:
    def start_day(self, info: DayInfo) -> None:
        pass

    def on_bar(self, bar: Bar) -> list:
        return []

    def end_day(self) -> None:
        pass

    def close(self) -> None:
        pass


class OrbDecider(Decider):
    def __init__(self, spec: StrategySpec):
        self.cfg: OrbSpec = spec.orb
        self.slip_pct, self.slip_min = spec.slippage_pct, spec.slippage_min_points

    def start_day(self, info: DayInfo) -> None:
        cfg = self.cfg
        self.active = not ((cfg.weekdays and info.weekday not in cfg.weekdays) or (cfg.dte_min is not None and info.dte < cfg.dte_min) or (cfg.dte_max is not None and info.dte > cfg.dte_max))
        self.top, self.bottom = -np.inf, np.inf
        self.ready = False
        self.trades = 0
        self.position = None
        self.armed = True
        self.frame_high, self.frame_low = -np.inf, np.inf

    def _legs(self, bar: Bar, up: bool) -> Optional[List[LegOrder]]:
        cfg = self.cfg
        if cfg.instrument == "future":
            return [LegOrder("BUY" if up else "SELL", "FUT", 0.0, cfg.lots)]
        kind = ("PE" if up else "CE") if cfg.instrument == "short_option" else ("CE" if up else "PE")
        strike = bar.select(kind, cfg.strike)
        if strike is None:
            return None
        return [LegOrder("SELL" if cfg.instrument == "short_option" else "BUY", kind, strike, cfg.lots)]

    def _open(self, bar: Bar, up: bool) -> list:
        legs = self._legs(bar, up)
        if legs is None:
            return []
        self.trades += 1
        self.armed = False
        self.position = {"up": up, "leg": legs[0], "entry": None, "best": None}
        short = self.cfg.instrument == "short_option"
        return [Enter(legs, self.cfg.premium_stop_x if short and self.cfg.premium_stop_x else None)]

    def _manage(self, bar: Bar, up_signal: bool, down_signal: bool) -> list:
        cfg, pos = self.cfg, self.position
        leg = pos["leg"]
        if cfg.signal_stop == "range_other_side":
            hit = (bar.spot < self.bottom if pos["up"] else bar.spot > self.top) if cfg.stop_trigger == "close" else (bar.spot_low <= self.bottom if pos["up"] else bar.spot_high >= self.top)
            if hit:
                self.position = None
                return [ExitAll("stop")]
        if leg.kind != "FUT":
            price = bar.last(leg.kind, leg.strike)
            if np.isfinite(price):
                if pos["entry"] is None:
                    pos["entry"], pos["best"] = price, price
                short = leg.action == "SELL"
                pos["best"] = min(pos["best"], price) if short else max(pos["best"], price)
                if short and cfg.premium_stop_x and bar.high(leg.kind, leg.strike) >= pos["entry"] * cfg.premium_stop_x:
                    self.position = None           # the engine closes this leg at its stop
                    return []
                if cfg.target_mode == "premium_multiple" and (price <= pos["entry"] * cfg.target_value if short else price >= pos["entry"] * cfg.target_value):
                    self.position = None
                    return [ExitAll("target")]
                if cfg.option_trail_pct:
                    level = pos["best"] * (1 + cfg.option_trail_pct / 100.0) if short else pos["best"] * (1 - cfg.option_trail_pct / 100.0)
                    if (price >= level if short else price <= level):
                        self.position = None
                        return [ExitAll("trailing_stop")]
        opposite = down_signal if pos["up"] else up_signal
        if opposite and cfg.reverse_on_opposite and self.trades < cfg.max_trades_per_day and bar.time <= cfg.last_entry:
            turn = not pos["up"]
            self.position = None
            return [ExitAll("reverse")] + self._open(bar, turn)
        return []

    def on_bar(self, bar: Bar) -> list:
        cfg = self.cfg
        if not self.active or not np.isfinite(bar.spot):
            return []
        start = to_minutes(cfg.range_start)
        if bar.minute < start:
            return []
        if bar.minute < start + cfg.range_minutes:
            self.top, self.bottom = max(self.top, bar.spot_high), min(self.bottom, bar.spot_low)
            return []
        if not self.ready:
            width = self.top - self.bottom
            self.ready = np.isfinite(width)
            if (cfg.range_min is not None and width < cfg.range_min) or (cfg.range_max is not None and width > cfg.range_max):
                self.active = False
                return []
        if not self.ready or (bar.minute - start - cfg.range_minutes + 1) % cfg.timeframe:
            return []
        up = bar.spot > self.top + cfg.buffer and cfg.direction in ("both", "long")
        down = bar.spot < self.bottom - cfg.buffer and cfg.direction in ("both", "short")
        if self.position is not None:
            return self._manage(bar, up, down)
        if cfg.reset_inside and self.bottom <= bar.spot <= self.top:
            self.armed = True
        allowed = (self.armed or not cfg.reset_inside) and self.trades < cfg.max_trades_per_day and bar.time <= cfg.last_entry
        return self._open(bar, up) if allowed and (up or down) else []


class PremiumTriggerDecider(Decider):
    """Sell the structure when the ATM straddle rises from its low since the last sale."""

    def __init__(self, spec: StrategySpec):
        self.spec, self.cfg = spec, spec.premium_trigger
        self.group = spec.groups[0]

    def start_day(self, info: DayInfo) -> None:
        self.low = np.inf
        self.sales = 0
        self.done = False
        self.book: List[dict] = []

    def _risk(self, bar: Bar) -> list:
        cfg = self.cfg
        credit = pnl = 0.0
        for leg in self.book:
            price = bar.last(leg["kind"], leg["strike"])
            if leg["entry"] is None and np.isfinite(price):
                leg["entry"] = price
            if leg["entry"] is None:
                continue
            stop = self.spec.stop_multiplier
            if leg["exit"] is None and self.spec.stop_mode == "per_leg" and leg["action"] == "SELL" and bar.high(leg["kind"], leg["strike"]) >= leg["entry"] * stop:
                leg["exit"] = leg["entry"] * stop
            mark = leg["exit"] if leg["exit"] is not None else (price if np.isfinite(price) else leg["entry"])
            sign = -1.0 if leg["action"] == "SELL" else 1.0
            credit += -sign * leg["entry"] * leg["lots"]
            pnl += sign * (mark - leg["entry"]) * leg["lots"]
        if credit <= 0:
            return []
        if cfg.day_stop_pct is not None and pnl <= -cfg.day_stop_pct / 100.0 * credit:
            self.done = True
            return [ExitAll("day_stop")]
        if cfg.day_target_pct is not None and pnl >= cfg.day_target_pct / 100.0 * credit:
            self.done = True
            return [ExitAll("day_target")]
        return []

    def on_bar(self, bar: Bar) -> list:
        actions = self._risk(bar)
        if self.done or actions:
            return actions
        if not np.isfinite(bar.straddle):
            return []
        self.low = min(self.low, bar.straddle)
        times = self.group.times
        if not (times[0] <= bar.time <= times[-1]) or bar.time not in times or self.sales >= self.cfg.max_sales:
            return []
        first = self.cfg.first_sale and self.sales == 0
        if not first and bar.straddle < self.low * (1 + self.cfg.rise_from_low_pct / 100.0):
            return []
        legs = []
        for leg in self.group.legs:
            strike = bar.select(leg.type, leg.strike)
            if strike is None:
                return []
            legs.append(LegOrder(leg.action, leg.type, strike, leg.lots))
        self.sales += 1
        self.low = bar.straddle
        self.book += [{"kind": l.kind, "strike": l.strike, "action": l.action, "lots": l.lots, "entry": None, "exit": None} for l in legs]
        return [Enter(legs)]


def build_decider(spec: StrategySpec) -> Optional[Decider]:
    if spec.orb:
        return OrbDecider(spec)
    if spec.premium_trigger:
        return PremiumTriggerDecider(spec)
    if spec.code:
        from .code_runner import CodeDecider
        return CodeDecider(spec.code)
    return None

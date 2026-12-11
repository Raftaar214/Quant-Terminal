"""Vectorised options backtester.

Each (symbol, expiry) becomes minute x contract NumPy matrices. Strike selection, fills, stops,
targets, exits and P&L are array operations across every entry at once; the only Python loops
are over expiries and trading days.

Rules that prevent look-ahead:
  * signals use prices up to the close of minute t; orders fill at the open of a later minute
  * per-leg stops trigger inside a bar; combined stops, targets and daily limits are decided at
    a bar close and fill at the next bar's open
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import math

import numpy as np
import pandas as pd

from . import black76
from .config import DEFAULT_COST_RATES, expiry_close, instruments, lot_size
from .costs import order_cost, slipped, validate_rates
from .deciders import Bar, DayInfo, Decider, Enter, ExitAll, build_decider
from .marketdata import DataNotFound, preflight, read_futures, read_options, read_spot, session_minutes
from .metrics import compute_metrics
from .selectors import ChainView, select_strikes
from .strategy_spec import StrategySpec, StrikeRule, parse_strategy, to_minutes, with_symbols

NEVER = np.iinfo(np.int64).max // 2
FRESH_MINUTES = 5
FORWARD_FFILL = 5
GRID_MINUTES = 24 * 60        # one slot per minute of the day, so NSE and MCX line up by clock time
STOP, TARGET, TIME, EXPIRY, LIMIT, OPEN_AT_END, MOVED, DELTA, REVERSE, TRAIL, DAY_STOP, DAY_TARGET, SIGNAL = range(1, 14)
REASON_NAMES = {STOP: "stop", TARGET: "target", TIME: "time", EXPIRY: "expiry", LIMIT: "daily_limit", OPEN_AT_END: "open_at_end", MOVED: "moved_stop",
                DELTA: "delta", REVERSE: "reverse", TRAIL: "trailing_stop", DAY_STOP: "day_stop", DAY_TARGET: "day_target", SIGNAL: "signal_exit"}
REASON_CODES = {name: code for code, name in REASON_NAMES.items()}


class BacktestCancelled(Exception):
    pass


@dataclass
class Market:
    symbol: str
    expiry: str
    days: List[str]
    minutes: np.ndarray
    day_of: np.ndarray
    day_start: np.ndarray
    day_end: np.ndarray
    first_minute: int
    strikes: np.ndarray
    open: np.ndarray
    high: np.ndarray
    last: np.ndarray
    fresh: np.ndarray
    delta: Optional[np.ndarray]
    spot: np.ndarray
    forward: np.ndarray
    step: np.ndarray
    years_left: np.ndarray
    spot_high: Optional[np.ndarray] = None
    spot_low: Optional[np.ndarray] = None
    future: Optional[Dict[str, np.ndarray]] = None

    @property
    def n(self) -> int:
        return len(self.minutes)

    @property
    def k(self) -> int:
        return len(self.strikes)

    def with_future(self, name: str) -> np.ndarray:
        """Price matrix with the future appended as the last column."""
        base = getattr(self, name)
        extra = self.future[name] if self.future is not None else np.full(self.n, np.nan)
        return np.c_[base, extra]


class MarketBar(Bar):
    """One closed minute of historical data."""

    def __init__(self, m: Market, i: int, spec: StrategySpec):
        self.m, self.i, self.spec = m, i, spec
        stamp = str(m.minutes[i])
        self.time, self.minute = stamp[11:16], to_minutes(stamp[11:16])
        self.spot, self.forward, self.step = float(m.spot[i]), float(m.forward[i]), float(m.step[i])
        self.spot_high = float(m.spot_high[i]) if np.isfinite(m.spot_high[i]) else self.spot
        self.spot_low = float(m.spot_low[i]) if np.isfinite(m.spot_low[i]) else self.spot
        reference = self.spot if spec.atm_source == "spot" else self.forward
        self.atm = float(np.floor(reference / self.step + 0.5) * self.step) if np.isfinite(reference) else float("nan")
        self.prices = np.where(m.fresh[i], m.last[i], np.nan)
        at = int(np.clip(np.searchsorted(m.strikes, self.atm), 0, m.k - 1)) if np.isfinite(self.atm) else 0
        self.at_money = at if m.strikes[at] == self.atm else None
        self.straddle = float(self.prices[at] + self.prices[at + m.k]) if self.at_money is not None else float("nan")
        self._iv = None

    @property
    def atm_iv(self) -> float:
        if self._iv is None:
            self._iv = float("nan")
            if self.at_money is not None:
                m, at = self.m, self.at_money
                vols = [black76.implied_vol(self.prices[at], self.forward, self.atm, m.years_left[self.i], True),
                        black76.implied_vol(self.prices[at + m.k], self.forward, self.atm, m.years_left[self.i], False)]
                finite = [float(v) for v in vols if np.isfinite(v)]
                self._iv = float(np.mean(finite)) if finite else float("nan")
        return self._iv

    def _col(self, kind: str, strike: float) -> Optional[int]:
        at = int(np.searchsorted(self.m.strikes, strike))
        if at >= self.m.k or self.m.strikes[at] != strike:
            return None
        return at + (self.m.k if kind == "PE" else 0)

    def last(self, kind: str, strike: float) -> float:
        if kind == "FUT":
            return float(self.m.future["last"][self.i]) if self.m.future is not None else float("nan")
        col = self._col(kind, strike)
        return float(self.prices[col]) if col is not None else float("nan")

    def high(self, kind: str, strike: float) -> float:
        col = self._col(kind, strike)
        return float(self.m.high[self.i, col]) if col is not None else float("nan")

    def _deltas(self, kind: str) -> np.ndarray:
        m, k = self.m, self.m.k
        side = 0 if kind == "CE" else k
        prices = self.prices[side:side + k]
        if m.delta is not None:
            return np.where(np.isfinite(prices), m.delta[self.i, side:side + k], np.nan)
        vols = black76.implied_vol(prices, self.forward, m.strikes, m.years_left[self.i], kind == "CE")
        return black76.delta(self.forward, m.strikes, m.years_left[self.i], vols, kind == "CE")

    def delta(self, kind: str, strike: float) -> float:
        col = self._col(kind, strike)
        return float("nan") if col is None else float(self._deltas(kind)[col % self.m.k])

    def select(self, kind: str, rule: StrikeRule) -> Optional[float]:
        m, k = self.m, self.m.k
        side = 0 if kind == "CE" else k
        one = lambda value: np.array([value], dtype=float)
        deltas = self._deltas(kind)[None, :] if rule.rule == "delta" else np.full((1, k), np.nan)
        view = ChainView(m.strikes, self.prices[side:side + k][None, :], deltas, one(self.atm), one(self.step), one(self.straddle), one(self.atm_iv), one(self.forward))
        chosen = int(select_strikes(view, kind, rule)[0])
        return None if chosen < 0 else float(m.strikes[chosen])


def _ffill_limited(values: np.ndarray, day_start_of: np.ndarray, limit: int) -> np.ndarray:
    index = np.arange(len(values))
    source = np.maximum.accumulate(np.where(np.isfinite(values), index, -1))
    usable = (source >= 0) & (source >= day_start_of) & (index - source <= limit)
    return np.where(usable, values[np.maximum(source, 0)], np.nan)


def parity_forward(last: np.ndarray, fresh: np.ndarray, strikes: np.ndarray) -> np.ndarray:
    """Median of K + C - P over the three strikes where calls and puts are closest in price."""
    k = len(strikes)
    calls, puts = last[:, :k], last[:, k:]
    both = fresh[:, :k] & fresh[:, k:]
    gap = np.where(both, np.abs(calls - puts), np.inf)
    take = min(3, k)
    nearest = np.argpartition(gap, take - 1, axis=1)[:, :take]
    rows = np.arange(len(last))[:, None]
    estimate = strikes[nearest] + calls[rows, nearest] - puts[rows, nearest]
    estimate = np.where(np.isfinite(gap[rows, nearest]), estimate, np.nan)
    ordered = np.sort(estimate, axis=1)          # NaN sorts last
    count = np.isfinite(estimate).sum(axis=1)
    low, high = ordered[rows[:, 0], np.maximum((count - 1) // 2, 0)], ordered[rows[:, 0], np.maximum(count // 2, 0)]
    return np.where(count > 0, 0.5 * (low + high), np.nan)


def build_market(symbol: str, expiry: str, days: Sequence[str], manifest: dict) -> Optional[Market]:
    days64 = np.array(days, dtype="datetime64[D]")
    first = session_minutes(symbol, days[0])[0]
    counts = np.array([session_minutes(symbol, d)[1] - first + 1 for d in days])
    day_start = np.concatenate([[0], np.cumsum(counts)[:-1]])
    day_end = day_start + counts - 1
    n = int(counts.sum())
    day_of = np.repeat(np.arange(len(days)), counts)
    offsets = np.arange(n) - day_start[day_of]
    minutes = days64[day_of].astype("datetime64[m]") + (offsets + first).astype("timedelta64[m]")

    raw = read_options(symbol, expiry, manifest, days[0], days[-1], bool(manifest.get("has_delta")))
    ts = raw["ts"]
    if ts.size == 0:
        return None
    stamp_day = ts.astype("datetime64[D]")
    where = np.clip(np.searchsorted(days64, stamp_day), 0, len(days) - 1)
    offset = (ts - stamp_day.astype("datetime64[m]")).astype(np.int64) - first
    keep = (days64[where] == stamp_day) & (offset >= 0) & (offset < counts[where])
    o, h, l, c = (np.asarray(raw[x], dtype=float) for x in ("open", "high", "low", "close"))
    with np.errstate(invalid="ignore"):
        keep &= (o > 0) & (h > 0) & (l > 0) & (c > 0)
        keep &= (h >= np.maximum.reduce([o, c, l]) - 1e-6) & (l <= np.minimum.reduce([o, c, h]) + 1e-6)
    if not keep.any():
        return None
    minute_index = day_start[where[keep]] + offset[keep]
    strikes, strike_index = np.unique(np.asarray(raw["strike"], dtype=float)[keep], return_inverse=True)
    k = len(strikes)
    column = strike_index + k * (np.asarray(raw["opt_type"])[keep] == "PE")

    def matrix(values):
        out = np.full((n, 2 * k), np.nan)
        out[minute_index, column] = values[keep]      # repeated minute: the last row wins
        return out

    open_, high, close = matrix(o), matrix(h), matrix(c)
    rows, cols = np.arange(n)[:, None], np.arange(2 * k)[None, :]
    source = np.maximum.accumulate(np.where(np.isfinite(close), rows, -1), axis=0)
    last = np.where(source >= 0, close[np.maximum(source, 0), cols], np.nan)
    fresh_from = np.maximum(day_start[day_of], np.arange(n) - FRESH_MINUTES)[:, None]
    fresh = source >= fresh_from

    delta = None
    if manifest.get("has_delta"):
        printed = matrix(np.asarray(raw["delta"], dtype=float))
        delta = np.where(source >= 0, printed[np.maximum(source, 0), cols], np.nan)

    def on_axis(frame):
        """Place an index series on the minute axis."""
        out = {name: np.full(n, np.nan) for name in ("open", "high", "low", "close")}
        if frame["ts"].size:
            stamp = frame["ts"].astype("datetime64[D]")
            place = np.clip(np.searchsorted(days64, stamp), 0, len(days) - 1)
            off = (frame["ts"] - stamp.astype("datetime64[m]")).astype(np.int64) - first
            with np.errstate(invalid="ignore"):
                ok = (days64[place] == stamp) & (off >= 0) & (off < counts[place]) & (frame["close"] > 0)
            for name in out:
                out[name][day_start[place[ok]] + off[ok]] = frame[name][ok]
        return out

    index = on_axis(read_spot(symbol, manifest, days[0], days[-1]))
    spot = _ffill_limited(index["close"], day_start[day_of], FORWARD_FFILL)
    futures_raw = read_futures(symbol, manifest, days[0], days[-1])
    future = None
    if futures_raw is not None:
        bars = on_axis(futures_raw)
        future = {"open": bars["open"], "high": bars["high"], "last": _ffill_limited(bars["close"], day_start[day_of], FORWARD_FFILL)}

    forward = _ffill_limited(parity_forward(last, fresh, strikes), day_start[day_of], FORWARD_FFILL)
    default_step = float(instruments()[symbol]["strike_step"])
    step_by_day = np.full(len(days), default_step)
    for d in range(len(days)):
        a, b = day_start[d], day_end[d] + 1
        centre = forward[a:b] if np.isfinite(forward[a:b]).any() else spot[a:b]
        if not np.isfinite(centre).any():
            continue
        mid = float(np.nanmedian(centre))
        listed = strikes[np.isfinite(close[a:b]).any(axis=0)[:k] | np.isfinite(close[a:b]).any(axis=0)[k:]]
        near = listed[np.abs(listed - mid) <= 0.03 * mid]
        gaps = np.diff(near)
        if gaps.size:
            step_by_day[d] = float(gaps.min())
        basis = forward[a:b] - spot[a:b]
        fallback = spot[a:b] + (float(np.nanmedian(basis)) if np.isfinite(basis).any() else 0.0)
        forward[a:b] = np.where(np.isfinite(forward[a:b]), forward[a:b], fallback)

    close_minute = to_minutes(expiry_close(symbol, expiry))
    expiry_at = np.datetime64(expiry, "m") + np.timedelta64(close_minute, "m")
    remaining = (expiry_at - (minutes + np.timedelta64(1, "m"))).astype(np.int64)
    years = np.maximum(remaining, 0) / (365.0 * 24 * 60)
    return Market(symbol, expiry, list(days), minutes, day_of, day_start, day_end, first, strikes, open_, high,
                  last, fresh, delta, spot, forward, step_by_day[day_of], years, index["high"], index["low"], future)


@dataclass
class Skips:
    day: List[np.ndarray] = field(default_factory=list)
    minute: List[np.ndarray] = field(default_factory=list)
    reason: List[str] = field(default_factory=list)
    count: List[int] = field(default_factory=list)


class Book:
    """All entries of one symbol and expiry, with their exit plan and P&L path."""

    def __init__(self, m: Market, spec: StrategySpec, planned_days: Sequence[str], share: Dict[str, float], rates,
                 decider: Optional[Decider] = None, calendar: Optional[Sequence[str]] = None):
        self.symbol, self.expiry, self.days, self.minutes = m.symbol, m.expiry, m.days, m.minutes
        self.day_of, self.day_start, self.day_end = m.day_of, m.day_start, m.day_end
        self.first_minute, self.spec, self.rates, self.strikes = m.first_minute, spec, rates, m.strikes
        self.skips: List[dict] = []
        self.n = m.n
        if decider is not None:
            self._dynamic_entries(m, planned_days, share, decider, calendar or m.days)
        else:
            self._open_entries(m, planned_days, share)
        if self.entries:
            self._plan_exits(m)
            self.alive = np.ones(self.entries, dtype=bool)
            self.total_path = self._path()
        else:
            self.total_path = np.zeros(self.n)
            self.alive = np.zeros(0, dtype=bool)

    # entries
    def _skip(self, m: Market, signals: np.ndarray, reason: str) -> None:
        for i in signals.tolist():
            self.skips.append({"symbol": m.symbol, "date": str(m.minutes[i])[:10],
                               "signal_time": str(m.minutes[i])[11:16], "reason": reason})

    def _time_exit_by_day(self, m: Market) -> np.ndarray:
        out = np.full(len(m.days), -1, dtype=np.int64)
        if self.spec.exit_kind == "intraday":
            offset = to_minutes(self.spec.intraday_at) - m.first_minute
            out = np.clip(m.day_start + offset, m.day_start, m.day_end)
        return out

    def _open_entries(self, m: Market, planned_days: Sequence[str], share: Dict[str, float]) -> None:
        spec = self.spec
        index_of = {d: i for i, d in enumerate(m.days)}
        planned = np.array([index_of[d] for d in planned_days if d in index_of], dtype=np.int64)
        share_by_day = np.array([share.get(d, 1.0) for d in m.days])
        lot = lot_size(m.symbol, m.expiry) * spec.lots_multiplier(m.symbol)
        tx_by_day = self._time_exit_by_day(m)
        next_open = np.minimum.accumulate(np.where(np.isfinite(m.open), np.arange(m.n)[:, None], NEVER)[::-1], axis=0)[::-1]
        k = m.k
        parts = []
        for number, group in enumerate(spec.groups):
            offsets = np.array([to_minutes(t) - m.first_minute for t in group.times], dtype=np.int64)
            signals = (m.day_start[planned][:, None] + offsets[None, :]).ravel()
            days = np.repeat(planned, len(offsets))
            inside = (np.tile(offsets, len(planned)) >= 0) & (signals <= m.day_end[days])
            self._skip(m, m.day_start[days[~inside]], "outside_session")
            signals, days = signals[inside], days[inside]
            if signals.size == 0:
                continue
            tx = tx_by_day[days]
            late = (tx >= 0) & (signals + 1 >= tx)
            self._skip(m, signals[late], "after_exit_time")
            signals, days = signals[~late], days[~late]
            if signals.size == 0:
                continue

            reference = m.spot[signals] if spec.atm_source == "spot" else m.forward[signals]
            forward = m.forward[signals]
            no_forward = ~np.isfinite(reference) | ~np.isfinite(forward)
            self._skip(m, signals[no_forward], "no_forward")
            signals, days, reference, forward = signals[~no_forward], days[~no_forward], reference[~no_forward], forward[~no_forward]
            if signals.size == 0:
                continue

            step = m.step[signals]
            atm = np.floor(reference / step + 0.5) * step
            prices = np.where(m.fresh[signals], m.last[signals], np.nan)
            calls, puts = prices[:, :k], prices[:, k:]
            rows = np.arange(len(signals))
            at = np.clip(np.searchsorted(m.strikes, atm), 0, k - 1)
            exact = m.strikes[at] == atm
            straddle = np.where(exact, calls[rows, at] + puts[rows, at], np.nan)
            years = m.years_left[signals]
            needs_iv = spec.iv_min is not None or spec.iv_max is not None or any(l.strike.rule == "iv_move" for l in group.legs)
            atm_iv = np.full(len(signals), np.nan)
            if needs_iv:
                ce_iv = black76.implied_vol(calls[rows, at], forward, atm, years, True)
                pe_iv = black76.implied_vol(puts[rows, at], forward, atm, years, False)
                both = np.stack([ce_iv, pe_iv])
                count = np.isfinite(both).sum(axis=0)
                atm_iv = np.where(count > 0, np.nansum(both, axis=0) / np.maximum(count, 1), np.nan)
                atm_iv = np.where(exact, atm_iv, np.nan)

            blocked = np.zeros(len(signals), dtype=bool)
            if spec.iv_min is not None or spec.iv_max is not None:
                missing = ~np.isfinite(atm_iv)
                self._skip(m, signals[missing], "no_atm_iv")
                pct = atm_iv * 100.0
                outside = (~missing) & (((pct < spec.iv_min) if spec.iv_min is not None else False) |
                                        ((pct > spec.iv_max) if spec.iv_max is not None else False))
                self._skip(m, signals[outside], "iv_filter")
                blocked = missing | outside

            deltas = self._deltas(m, signals, prices, forward, years, group)
            picks = np.full((len(signals), len(group.legs)), -1, dtype=np.int64)
            for j, leg in enumerate(group.legs):
                side = 0 if leg.type == "CE" else k
                view = ChainView(m.strikes, prices[:, side:side + k], deltas[:, side:side + k], atm, step, straddle, atm_iv, forward)
                chosen = select_strikes(view, leg.type, leg.strike)
                picks[:, j] = np.where(chosen >= 0, chosen + side, -1)
            no_strike = (~blocked) & (picks < 0).any(axis=1)
            self._skip(m, signals[no_strike], "no_strike")
            usable = ~(blocked | no_strike)
            signals, days, picks = signals[usable], days[usable], picks[usable]
            if signals.size == 0:
                continue

            limit = np.minimum(signals + 1 + spec.fill_buffer_min, m.day_end[days] + 1)
            tx = tx_by_day[days]
            limit = np.where(tx >= 0, np.minimum(limit, tx), limit)
            after = np.minimum(signals + 1, m.n - 1)
            fills = next_open[after[:, None], picks]
            filled = ((signals + 1 < m.n)[:, None] & (fills < limit[:, None])).all(axis=1)
            self._skip(m, signals[~filled], "no_fill")
            if filled.any():
                parts.append((signals[filled], days[filled], np.full(int(filled.sum()), number), picks[filled], fills[filled], group))

        self.entries = sum(len(p[0]) for p in parts)
        if not self.entries:
            return
        order_key, signal, day, grp, col, fill, sign, qty, entry_of, offsets = [], [], [], [], [], [], [], [], [], []
        base = 0
        for signals, days, numbers, picks, fills, group in parts:
            lots = np.array([leg.lots for leg in group.legs], dtype=float)
            signs = np.array([leg.sign for leg in group.legs], dtype=float)
            count, width = len(signals), len(group.legs)
            signal.append(signals)
            day.append(days)
            grp.append(numbers)
            col.append(picks.ravel())
            fill.append(fills.ravel())
            sign.append(np.tile(signs, count))
            qty.append((lots[None, :] * lot * share_by_day[days][:, None]).ravel())
            entry_of.append(np.repeat(np.arange(base, base + count), width))
            base += count
        self.signal = np.concatenate(signal)
        self.entry_day = np.concatenate(day)
        self.group = np.concatenate(grp)
        leg_entry = np.concatenate(entry_of)
        rank = np.lexsort((self.group, self.signal))
        position = np.empty(self.entries, dtype=np.int64)
        position[rank] = np.arange(self.entries)
        self.signal, self.entry_day, self.group = self.signal[rank], self.entry_day[rank], self.group[rank]
        leg_order = np.argsort(position[leg_entry], kind="stable")
        self.entry_of = position[leg_entry][leg_order]
        self.col = np.concatenate(col)[leg_order]
        self.fill = np.concatenate(fill)[leg_order]
        self.sign = np.concatenate(sign)[leg_order]
        self.qty = np.concatenate(qty)[leg_order]
        self._finish_entries(m)

    def _finish_entries(self, m: Market) -> None:
        spec, k = self.spec, m.k
        self.offsets = np.flatnonzero(np.r_[True, self.entry_of[1:] != self.entry_of[:-1]])
        self.start = np.maximum.reduceat(self.fill, self.offsets)
        self.is_buy = self.sign > 0
        self.is_fut = self.col == 2 * k
        self.entry_px = slipped(m.with_future("open")[self.fill, self.col], self.is_buy, spec.slippage_pct, spec.slippage_min_points)
        self.strike = np.where(self.is_fut, 0.0, m.strikes[self.col % k])
        self.is_call = self.col < k
        if not hasattr(self, "forced"):
            self.forced = np.full(self.entries, NEVER, dtype=np.int64)
            self.forced_reason = np.full(self.entries, SIGNAL, dtype=np.int8)
            self.stop_override = np.full(self.entries, np.nan)
        config = spec.symbol_config(m.symbol)
        self.margin_known, self.margin_by_leg, self.margin_estimated = True, bool(config.margin_per_qty), False
        self.leg_margin = np.zeros(len(self.col))
        if self.margin_by_leg:
            self.leg_margin = float(config.margin_per_qty) * self.qty
        else:
            ends = np.r_[self.offsets[1:], len(self.col)]
            kinds = np.where(self.is_fut, "FUT", np.where(self.is_call, "CE", "PE"))
            for number, (a, b) in enumerate(zip(self.offsets.tolist(), ends.tolist())):
                value = position_margin(spec, m.symbol, m.expiry, int(self.group[number]), self.qty[a:b].tolist())
                if value is None:
                    self.margin_estimated = True
                    underlying = m.spot[self.signal[number]] if np.isfinite(m.spot[self.signal[number]]) else m.forward[self.signal[number]]
                    value = estimate_margin(m.symbol, [{"action": "BUY" if self.is_buy[j] else "SELL", "type": kinds[j], "strike": self.strike[j],
                                                        "qty": self.qty[j], "price": self.entry_px[j]} for j in range(a, b)],
                                            float(underlying), m.days[self.entry_day[number]] == m.expiry)
                self.leg_margin[a] = value

    def _dynamic_entries(self, m: Market, planned_days: Sequence[str], share: Dict[str, float], decider: Decider, calendar: Sequence[str]) -> None:
        """Ask the decider what to do at the close of each minute, then build entries from its orders."""
        spec, k = self.spec, m.k
        lot = lot_size(m.symbol, m.expiry) * spec.lots_multiplier(m.symbol)
        tx_by_day = self._time_exit_by_day(m)
        all_open = m.with_future("open")
        next_open = np.minimum.accumulate(np.where(np.isfinite(all_open), np.arange(m.n)[:, None], NEVER)[::-1], axis=0)[::-1]
        index_of = {d: i for i, d in enumerate(m.days)}
        cal = list(calendar)
        signal, day, entry_of, col, fill, sign, qty, forced, reasons, overrides, open_ids = [], [], [], [], [], [], [], [], [], [], []
        for name in planned_days:
            if name not in index_of:
                continue
            d = index_of[name]
            dte = cal.index(m.expiry) - cal.index(name) if m.expiry in cal and name in cal else len(m.days) - 1 - d
            decider.start_day(DayInfo(name, m.symbol, m.expiry, dte, float(lot_size(m.symbol, m.expiry))))
            for i in range(int(m.day_start[d]), int(m.day_end[d]) + 1):
                for action in decider.on_bar(MarketBar(m, i, spec)):
                    if isinstance(action, ExitAll):
                        for number in open_ids:
                            if forced[number] == NEVER:
                                forced[number], reasons[number] = i, REASON_CODES.get(action.reason, SIGNAL)
                        open_ids = []
                        continue
                    limit = min(i + 1 + spec.fill_buffer_min, int(m.day_end[d]) + 1)
                    if tx_by_day[d] >= 0:
                        limit = min(limit, int(tx_by_day[d]))
                    columns = []
                    for leg in action.legs:
                        if leg.kind == "FUT":
                            columns.append(2 * k)
                            continue
                        at = int(np.searchsorted(m.strikes, leg.strike))
                        columns.append(at + (k if leg.kind == "PE" else 0) if at < k and m.strikes[at] == leg.strike else -1)
                    time_label = str(m.minutes[i])[11:16]
                    if min(columns) < 0:
                        self.skips.append({"symbol": m.symbol, "date": name, "signal_time": time_label, "reason": "no_strike"})
                        continue
                    filled = next_open[min(i + 1, m.n - 1), columns]
                    if i + 1 >= m.n or (filled >= limit).any():
                        self.skips.append({"symbol": m.symbol, "date": name, "signal_time": time_label, "reason": "no_fill"})
                        continue
                    number = len(signal)
                    signal.append(i); day.append(d); forced.append(NEVER); reasons.append(SIGNAL)
                    overrides.append(np.nan if action.stop_multiple is None else action.stop_multiple)
                    open_ids.append(number)
                    for leg, column, at in zip(action.legs, columns, filled.tolist()):
                        entry_of.append(number); col.append(column); fill.append(at)
                        sign.append(1.0 if leg.action == "BUY" else -1.0)
                        qty.append(leg.lots * lot * share.get(name, 1.0))
            decider.end_day()
        self.entries = len(signal)
        if not self.entries:
            return
        self.signal, self.entry_day = np.array(signal, dtype=np.int64), np.array(day, dtype=np.int64)
        self.group = np.zeros(self.entries, dtype=np.int64)
        self.entry_of, self.col, self.fill = np.array(entry_of, dtype=np.int64), np.array(col, dtype=np.int64), np.array(fill, dtype=np.int64)
        self.sign, self.qty = np.array(sign, dtype=float), np.array(qty, dtype=float)
        self.forced, self.forced_reason = np.array(forced, dtype=np.int64), np.array(reasons, dtype=np.int8)
        self.stop_override = np.array(overrides, dtype=float)
        self._finish_entries(m)

    def _deltas(self, m, signals, prices, forward, years, group) -> np.ndarray:
        if not any(leg.strike.rule == "delta" for leg in group.legs):
            return np.full(prices.shape, np.nan)
        if m.delta is not None:
            return np.where(np.isfinite(prices), m.delta[signals], np.nan)
        k = m.k
        strikes = np.concatenate([m.strikes, m.strikes])[None, :]
        calls = np.r_[np.ones(k, bool), np.zeros(k, bool)][None, :]
        iv = black76.implied_vol(prices, forward[:, None], strikes, years[:, None], calls)
        return black76.delta(forward[:, None], strikes, years[:, None], iv, calls)

    # exits
    def _exit_fill(self, minute: np.ndarray, legs: np.ndarray):
        minute = np.minimum(minute, self.n - 1)
        price = self._open[minute, legs]
        stale = ~np.isfinite(price)
        return np.where(stale, self._last[minute, legs], price), stale

    def _plan_exits(self, m: Market) -> None:
        spec = self.spec
        n, legs = m.n, len(self.col)
        minute = np.arange(n)[:, None]
        self._open, self._high = m.with_future("open")[:, self.col], m.with_future("high")[:, self.col]
        carried = m.with_future("last")[:, self.col]
        self._last = np.where(np.isfinite(carried), carried, self.entry_px[None, :])
        is_sell = ~self.is_buy
        e = self.entry_of

        expiry_day = m.days[-1] == m.expiry
        settle = np.full(self.entries, n - 1, dtype=np.int64)
        if expiry_day and spec.settle_at:
            settle[:] = min(max(m.day_start[-1] + to_minutes(spec.settle_at) - m.first_minute, m.day_start[-1]), m.day_end[-1])
        tx = np.full(self.entries, -1, dtype=np.int64)
        if spec.exit_kind == "intraday":
            tx = self._time_exit_by_day(m)[self.entry_day]
        elif spec.exit_kind == "hold_days":
            target = self.entry_day + spec.hold_days
            within = target < len(m.days)
            on_expiry = within & (np.array(m.days)[np.minimum(target, len(m.days) - 1)] == m.expiry)
            at = to_minutes(spec.exit_at) - m.first_minute
            clipped = np.minimum(target, len(m.days) - 1)
            tx = np.where(within & ~on_expiry, np.clip(m.day_start[clipped] + at, m.day_start[clipped], m.day_end[clipped]), -1)
        settle = np.where((tx < 0) & (m.day_of[settle] == len(m.days) - 1), settle, n - 1)
        end_leg = np.where(tx >= 0, tx - 1, settle)
        end_decision = np.where(tx >= 0, tx - 1, settle - 1)

        exit_at = np.full(legs, NEVER, dtype=np.int64)
        raw = np.full(legs, np.nan)
        reason = np.zeros(legs, dtype=np.int8)
        scheduled = np.zeros(legs, dtype=bool)
        stale = np.zeros(legs, dtype=bool)

        multiple = np.where(np.isfinite(self.stop_override), self.stop_override, spec.stop_multiplier if spec.stop_mode == "per_leg" else np.nan)[e]
        if np.isfinite(multiple).any():
            def touched(level, earliest):
                """First bar whose high reaches the level, and the fill: the level, or the open after a gap."""
                with np.errstate(invalid="ignore"):
                    hit = (self._high >= level) & (minute >= earliest) & (minute <= end_leg[e]) & is_sell
                has, first = hit.any(axis=0), hit.argmax(axis=0)
                opening = self._open[first, np.arange(legs)]
                with np.errstate(invalid="ignore"):
                    gapped = np.isfinite(opening) & (opening >= level)
                return has, first, np.where(gapped, opening, level)

            has, first, price = touched(self.entry_px * multiple, self.start[e])
            exit_at = np.where(has, first, exit_at)
            raw = np.where(has, price, raw)
            reason = np.where(has, STOP, reason)
            if spec.move_after_decay_pct is not None:
                # The stop moves after a bar closes with enough decay, so it applies from the next bar.
                decayed = (self._last <= self.entry_px * (1 - spec.move_after_decay_pct / 100.0)) & (minute >= self.start[e]) & is_sell
                armed = np.where(decayed.any(axis=0), decayed.argmax(axis=0) + 1, NEVER)
                moved, moved_at, moved_price = touched(self.entry_px * spec.move_to_pct / 100.0, armed)
                earlier = moved & (moved_at < exit_at)
                exit_at = np.where(earlier, moved_at, exit_at)
                raw = np.where(earlier, moved_price, raw)
                reason = np.where(earlier, MOVED, reason)

        if spec.delta_exit_mode != "none":
            size = self._delta_path(m)
            base = size[self.signal[e], np.arange(legs)]
            limit = spec.delta_exit_level / 100.0 if spec.delta_exit_mode == "level" else spec.delta_exit_multiple * base
            with np.errstate(invalid="ignore"):
                breach = (size >= limit) & (minute >= self.start[e]) & (minute <= end_decision[e]) & is_sell & ~self.is_fut
            has, first = breach.any(axis=0), breach.argmax(axis=0)
            take = has & (exit_at > first)
            if take.any():
                at = first[take] + 1
                price, gone = self._exit_fill(at, np.flatnonzero(take))
                exit_at[take], raw[take], stale[take] = at, price, gone
                reason[take], scheduled[take] = DELTA, True

        marked = np.where(minute >= exit_at, raw, self._last)
        pnl_path = np.add.reduceat(self.sign * (marked - self.entry_px) * self.qty, self.offsets, axis=1)
        sold_path = np.add.reduceat(marked * self.qty * is_sell, self.offsets, axis=1)
        sold_ref = np.add.reduceat(self.entry_px * self.qty * is_sell, self.offsets)
        credit = np.add.reduceat(-self.sign * self.entry_px * self.qty, self.offsets)
        stop_hit = np.zeros(pnl_path.shape, dtype=bool)
        target_hit = np.zeros(pnl_path.shape, dtype=bool)
        if spec.stop_mode == "combined":
            stop_hit = (sold_ref > 0) & (sold_path >= spec.stop_multiplier * sold_ref)
        elif spec.stop_mode == "points":
            stop_hit = pnl_path <= -spec.stop_amount
        elif spec.stop_mode == "credit_pct":
            stop_hit = (credit > 0) & (pnl_path <= -spec.stop_pct * credit)
        if spec.target_mode == "combined_decay":
            target_hit = (sold_ref > 0) & (sold_path <= spec.target_k * sold_ref)
        elif spec.target_mode == "credit_pct":
            target_hit = (credit > 0) & (pnl_path >= spec.target_pct * credit)
        active = (minute >= self.start) & (minute <= end_decision)
        event = (stop_hit | target_hit) & active
        has_event = event.any(axis=0)
        decide = event.argmax(axis=0)
        was_stop = stop_hit[decide, np.arange(self.entries)]
        affected = has_event[e] & (exit_at > decide[e])
        if affected.any():
            at = decide[e][affected] + 1
            price, gone = self._exit_fill(at, np.flatnonzero(affected))
            exit_at[affected], raw[affected], stale[affected] = at, price, gone
            reason[affected] = np.where(was_stop[e][affected], STOP, TARGET)
            scheduled[affected] = True

        ordered = (self.forced[e] <= end_decision[e]) & (exit_at > self.forced[e])
        if ordered.any():
            at = self.forced[e][ordered] + 1
            price, gone = self._exit_fill(at, np.flatnonzero(ordered))
            exit_at[ordered], raw[ordered], stale[ordered] = at, price, gone
            reason[ordered], scheduled[ordered] = self.forced_reason[e][ordered], True

        if spec.stop_mode == "per_leg":
            has_sell = np.logical_or.reduceat(is_sell, self.offsets)
            sells_done = np.logical_and.reduceat(self.is_buy | (exit_at < NEVER), self.offsets)
            last_stop = np.maximum.reduceat(np.where(is_sell & (exit_at < NEVER), exit_at, -1), self.offsets)
            close_buys = self.is_buy & (exit_at == NEVER) & (has_sell & sells_done)[e] & (last_stop[e] + 1 < settle[e])
            close_buys &= (tx[e] < 0) | (last_stop[e] + 1 < tx[e])
            if close_buys.any():
                at = last_stop[e][close_buys] + 1
                price, gone = self._exit_fill(at, np.flatnonzero(close_buys))
                exit_at[close_buys], raw[close_buys], stale[close_buys] = at, price, gone
                reason[close_buys], scheduled[close_buys] = STOP, True

        timed = (exit_at == NEVER) & (tx[e] >= 0)
        if timed.any():
            price, gone = self._exit_fill(tx[e][timed], np.flatnonzero(timed))
            exit_at[timed], raw[timed], stale[timed] = tx[e][timed], price, gone
            reason[timed], scheduled[timed] = TIME, True

        remaining = exit_at == NEVER
        if remaining.any():
            at = settle[e][remaining]
            exit_at[remaining] = at
            if expiry_day:
                underlying = np.where(np.isfinite(m.spot[at]), m.spot[at], m.forward[at])
                strike = self.strike[remaining]
                value = np.where(self.is_call[remaining], np.maximum(underlying - strike, 0.0), np.maximum(strike - underlying, 0.0))
                value = np.where(self.is_fut[remaining], self._last[at, np.flatnonzero(remaining)], value)
                known = np.isfinite(value)
                raw[remaining] = np.where(known, value, self._last[at, np.flatnonzero(remaining)])
                stale[remaining] = ~known
                reason[remaining] = EXPIRY
            else:
                raw[remaining] = self._last[at, np.flatnonzero(remaining)]
                stale[remaining] = True
                reason[remaining] = OPEN_AT_END
        self.exit_at, self.exit_raw, self.reason, self.scheduled, self.stale = exit_at, raw, reason, scheduled, stale

    def _delta_path(self, m: Market) -> np.ndarray:
        """Size of each leg's delta at every minute close."""
        k = m.k
        columns = np.minimum(self.col, 2 * k - 1)
        if m.delta is not None:
            return np.abs(m.delta[:, columns])
        strikes = np.where(self.is_fut, np.nan, self.strike)[None, :]
        vols = black76.implied_vol(self._last, m.forward[:, None], strikes, m.years_left[:, None], self.is_call[None, :], iterations=40)
        return np.abs(black76.delta(m.forward[:, None], strikes, m.years_left[:, None], vols, self.is_call[None, :]))

    def _charge(self, price, qty, is_buy):
        fee = order_cost(price, qty, is_buy, "options", self.rates)
        return np.where(self.is_fut, order_cost(price, qty, is_buy, "futures", self.rates), fee) + self.spec.brokerage_per_order

    def _realise(self):
        spec = self.spec
        settled = self.reason == EXPIRY
        close_buy = ~self.is_buy
        price = np.where(settled, self.exit_raw, slipped(self.exit_raw, close_buy, spec.slippage_pct, spec.slippage_min_points))
        cost_in = self._charge(self.entry_px, self.qty, self.is_buy)
        cost_out = np.where(settled, 0.0, self._charge(price, self.qty, close_buy))
        return price, cost_in, cost_out

    def _path(self) -> np.ndarray:
        price, cost_in, cost_out = self._realise()
        minute = np.arange(self.n)[:, None]
        live = self.sign * (self._last - self.entry_px) * self.qty
        done = self.sign * (price - self.entry_px) * self.qty
        value = np.where(minute < self.fill, 0.0, np.where(minute < self.exit_at, live, done))
        charges = np.where(minute >= self.fill, cost_in, 0.0) + np.where(minute >= self.exit_at, cost_out, 0.0)
        return ((value - charges) * self.alive[self.entry_of]).sum(axis=1)

    def apply_daily_limit(self, breach: int) -> None:
        """Cancel entries not yet filled and close everything else at the next bar's open."""
        if not self.entries:
            return
        day = self.day_of[breach]
        cancel = self.alive & (self.entry_day == day) & (self.start > breach)
        for i in np.flatnonzero(cancel).tolist():
            self.skips.append({"symbol": self.symbol, "date": self.days[day],
                               "signal_time": str(self.minutes[self.signal[i]])[11:16], "reason": "daily_limit"})
        self.alive &= ~cancel
        already = (self.exit_at <= breach) | (self.scheduled & (self.exit_at == breach + 1))
        close = self.alive[self.entry_of] & ~already & (self.fill <= breach)
        if close.any():
            legs = np.flatnonzero(close)
            if breach + 1 < self.n:
                price, gone = self._exit_fill(np.full(legs.size, breach + 1), legs)
                self.exit_at[legs], self.exit_raw[legs], self.stale[legs] = breach + 1, price, gone
            else:
                self.exit_at[legs], self.exit_raw[legs], self.stale[legs] = breach, self._last[breach, legs], True
            self.reason[legs], self.scheduled[legs] = LIMIT, True
        self.total_path = self._path()

    # output
    def day_grid(self, day: str) -> Optional[np.ndarray]:
        """P&L since the previous close on a common minute grid, or None if not trading that day."""
        if day not in self.days:
            return None
        d = self.days.index(day)
        a, b = self.day_start[d], self.day_end[d] + 1
        base = self.total_path[a - 1] if a > 0 else 0.0
        clock = np.arange(GRID_MINUTES) - self.first_minute
        values = self.total_path[a:b][np.clip(clock, 0, b - a - 1)] - base
        values[clock < 0] = 0.0
        return values

    def margin_grid(self, day: str) -> Optional[np.ndarray]:
        """Margin blocked by open positions at each minute of the day, or None if the strategy sets no margin."""
        grid = np.zeros(GRID_MINUTES)
        if not self.entries or day not in self.days:
            return grid
        if not self.margin_known:
            return None
        d = self.days.index(day)
        a, b = self.day_start[d], self.day_end[d] + 1
        minute = np.arange(a, b)[:, None]
        end = self.exit_at if self.margin_by_leg else np.maximum.reduceat(self.exit_at, self.offsets)[self.entry_of]
        active = (minute >= self.fill) & (minute < end) & self.alive[self.entry_of]
        values = (active * self.leg_margin).sum(axis=1)
        grid[self.first_minute: self.first_minute + len(values)] = values[: GRID_MINUTES - self.first_minute]
        return grid

    def grid_to_minute(self, day: str, grid_index: int) -> int:
        d = self.days.index(day)
        return int(min(self.day_start[d] + max(grid_index - self.first_minute, 0), self.day_end[d]))

    def records(self, first_id: int):
        if not self.entries:
            return [], [], first_id
        price, cost_in, cost_out = self._realise()
        gross = self.sign * (price - self.entry_px) * self.qty
        minutes = self.minutes.astype("datetime64[m]").astype(str)
        trades, legs = [], []
        next_id = first_id
        ends = np.r_[self.offsets[1:], len(self.col)]
        for i, (a, b) in enumerate(zip(self.offsets.tolist(), ends.tolist())):
            if not self.alive[i]:
                continue
            order = a + np.argsort(self.exit_at[a:b], kind="stable")
            names = list(dict.fromkeys(REASON_NAMES[int(self.reason[j])] for j in order.tolist()))
            flags = []
            if self.stale[a:b].any():
                flags.append("stale_exit")
            if (self.reason[a:b] == OPEN_AT_END).any():
                flags.append("open_at_end")
            text = []
            for j in range(a, b):
                action, kind = ("BUY" if self.is_buy[j] else "SELL"), ("FUT" if self.is_fut[j] else "CE" if self.is_call[j] else "PE")
                strike = float(self.strike[j])
                legs.append({"entry_id": next_id, "symbol": self.symbol, "expiry": self.expiry, "type": kind, "strike": strike,
                             "action": action, "qty": float(self.qty[j]), "entry_ts": minutes[self.fill[j]],
                             "entry_price": round(float(self.entry_px[j]), 4), "exit_ts": minutes[min(self.exit_at[j], self.n - 1)],
                             "exit_price": round(float(price[j]), 4), "reason": REASON_NAMES[int(self.reason[j])],
                             "gross_pnl": round(float(gross[j]), 2), "costs": round(float(cost_in[j] + cost_out[j]), 2)})
                text.append(f"{action[0]} {strike:g}{kind}")
            total_gross, total_costs = float(gross[a:b].sum()), float((cost_in[a:b] + cost_out[a:b]).sum())
            trades.append({"entry_id": next_id, "symbol": self.symbol, "date": self.days[self.entry_day[i]], "expiry": self.expiry,
                           "structure": int(self.group[i]), "signal_ts": minutes[self.signal[i]], "fill_ts": minutes[self.start[i]],
                           "exit_ts": minutes[min(int(self.exit_at[a:b].max()), self.n - 1)], "legs": " | ".join(text),
                           "net_credit": round(float((-self.sign[a:b] * self.entry_px[a:b] * self.qty[a:b]).sum()), 2),
                           "exit_reason": "+".join(names), "gross_pnl": round(total_gross, 2), "costs": round(total_costs, 2),
                           "net_pnl": round(total_gross - total_costs, 2), "flags": ",".join(flags)})
            next_id += 1
        return trades, legs, next_id


# planning
def usable_expiries(manifest: dict) -> List[dict]:
    """Drop contracts whose data stops a month or more before they expire."""
    out = []
    for item in manifest["expiries"]:
        last = date.fromisoformat(item["last_ts"][:10])
        if date.fromisoformat(item["expiry"]) - last < timedelta(days=30):
            out.append(item)
    return sorted(out, key=lambda x: x["expiry"])


def plan_symbol(spec: StrategySpec, symbol: str, manifest: dict, date_from: str, date_to: str) -> Dict[str, List[str]]:
    """Map expiry to the days on which new entries are allowed."""
    calendar = manifest["trading_days"]
    expiries = usable_expiries(manifest)
    pool = [e["expiry"] for e in expiries]
    if spec.expiry_which == "current_month":
        monthly: Dict[str, str] = {}
        for expiry in pool:
            monthly[expiry[:7]] = expiry
        pool = sorted(monthly.values())
    has_bars = {e["expiry"]: set(e["days"]) for e in expiries}
    days = [d for d in calendar if date_from <= d <= date_to]
    plan: Dict[str, List[str]] = {}
    if not pool or not days:
        return plan
    cal64, pool64 = np.array(calendar, dtype="datetime64[D]"), np.array(pool, dtype="datetime64[D]")

    if spec.calendar_days_before_expiry is not None:
        for expiry, stamp in zip(pool, pool64):
            earliest = stamp - np.timedelta64(spec.calendar_days_before_expiry, "D")
            i = int(np.searchsorted(cal64, earliest))
            if i < len(calendar) and calendar[i] <= expiry and date_from <= calendar[i] <= date_to and calendar[i] in has_bars[expiry]:
                plan[expiry] = [calendar[i]]
        return plan

    days64 = np.array(days, dtype="datetime64[D]")
    chosen = np.searchsorted(pool64, days64) + (1 if spec.expiry_which == "next_week" else 0)
    valid = chosen < len(pool)
    picked = pool64[np.minimum(chosen, len(pool) - 1)]
    dte = np.searchsorted(cal64, picked, side="right") - np.searchsorted(cal64, days64, side="right")
    weekday = (days64.astype("datetime64[D]").astype(np.int64) + 3) % 7     # Monday is 0
    allowed = valid.copy()
    if spec.entry_dte:
        allowed &= np.isin(dte, spec.entry_dte)
    if spec.weekdays:
        allowed &= np.isin(weekday, spec.weekdays)
    # Days to expiry are counted on days that have data. If the data has a gap and skips the expiry day itself, that count is
    # wrong (the last day before the gap would look like expiry day), so such an expiry takes no entries.
    known, last_day = set(calendar), calendar[-1]
    for day, expiry in zip(np.array(days)[allowed].tolist(), picked[allowed].astype(str).tolist()):
        if expiry <= last_day and expiry not in known:
            continue
        if day in has_bars[expiry]:
            plan.setdefault(expiry, []).append(day)
    return plan


def episode_days(spec: StrategySpec, manifest: dict, expiry: str, planned: List[str]) -> List[str]:
    if spec.exit_kind == "intraday":
        return planned
    item = next(e for e in manifest["expiries"] if e["expiry"] == expiry)
    tradable = set(manifest["trading_days"])
    return [d for d in item["days"] if planned[0] <= d <= expiry and d in tradable]


def day_capital(spec: StrategySpec, symbol: str, expiry: str, share: float) -> float:
    if spec.capital is not None:
        return float(spec.capital)
    config = spec.symbol_config(symbol)
    if config.capital:
        return float(config.capital)
    lots = spec.lots_multiplier(symbol)
    if config.margin_per_structure:
        return sum(margin * len(group.times) for margin, group in zip(config.margin_per_structure, spec.groups)) * lots * share
    if config.margin_per_lot:
        return float(config.margin_per_lot) * lots * sum(len(g.times) * max(l.lots for l in g.legs) for g in spec.groups) * share
    return float(config.margin_per_qty) * lot_size(symbol, expiry) * lots * spec.units_per_day() * share


def estimate_margin(symbol: str, legs: Sequence[dict], underlying: Optional[float] = None, expiry_day: bool = False, config: Optional[dict] = None) -> float:
    """Estimated exchange margin (SPAN plus exposure) for a position when the strategy sets no margin.

    legs: dicts with action, type (CE, PE or FUT), strike, qty and price. Like exchange margin it has two parts:
      * risk part (SPAN): the largest loss of the whole position, premiums included, for any expiry price of the
        underlying within plus or minus price_scan of its current value. A hedged spread is charged at most its
        maximum loss, a short straddle about one side's move, and bought options their premium.
      * exposure part: exposure_rate x underlying x qty for every sold option (2% for index options), plus
        expiry_day_exposure_rate on its expiry day (another 2% under SEBI rules), and exposure_rate on futures.
    With price_scan 9.15% for NIFTY this matches Sensibull's standalone margin within about 1% for straddles,
    strangles, iron butterflies and iron condors, long and short.
    underlying is the spot or future price; the strikes are used when it is not known.
    The rates are in config/instruments.json, or in config for an instrument that file does not list.
    """
    config = config or instruments()[symbol]
    scan = float(config.get("price_scan", config.get("span_rate", 0.045)))
    base = float(config.get("exposure_rate", 0.02))
    exposure = base + (float(config.get("expiry_day_exposure_rate", 0.0)) if expiry_day else 0.0)
    options = [l for l in legs if l["type"] in ("CE", "PE")]
    futures = [l for l in legs if l["type"] == "FUT"]
    if underlying is not None and math.isfinite(float(underlying)) and float(underlying) > 0:
        spot = float(underlying)
    else:
        marks = [float(l["strike"]) for l in options] + [float(l["price"]) for l in futures]
        spot = sum(marks) / len(marks) if marks else 0.0
    if spot <= 0:
        return 0.0
    total = sum(exposure * spot * float(l["qty"]) for l in options if l["action"] == "SELL")
    total += sum(base * float(l["price"]) * float(l["qty"]) for l in futures)

    def pnl(price: float) -> float:
        out = 0.0
        for l in options:
            intrinsic = max(price - float(l["strike"]), 0.0) if l["type"] == "CE" else max(float(l["strike"]) - price, 0.0)
            out += (1.0 if l["action"] == "BUY" else -1.0) * (intrinsic - float(l["price"])) * float(l["qty"])
        for l in futures:
            out += (1.0 if l["action"] == "BUY" else -1.0) * (price - float(l["price"])) * float(l["qty"])
        return out

    low, high = spot * (1.0 - scan), spot * (1.0 + scan)
    # the profit is piecewise linear in the expiry price, so its lowest point in the range is at an end or a strike
    points = [low, spot, high] + [float(l["strike"]) for l in options if low <= float(l["strike"]) <= high]
    risk = max(0.0, -min(pnl(price) for price in points))
    return float(total + risk)


def position_margin(spec: StrategySpec, symbol: str, expiry: str, structure: int, leg_qty: Sequence[float], first_leg_qty: Optional[float] = None) -> Optional[float]:
    """Margin blocked by one open position, on the same basis as the strategy's capital. None when only a fixed capital is set."""
    config = spec.symbol_config(symbol)
    if not leg_qty:
        return 0.0
    if config.margin_per_qty:
        return float(config.margin_per_qty) * float(sum(leg_qty))
    lot = lot_size(symbol, expiry)
    if config.margin_per_lot:
        return float(config.margin_per_lot) * max(leg_qty) / lot
    if config.margin_per_structure and structure < len(config.margin_per_structure) and structure < len(spec.groups):
        group = spec.groups[structure]
        full = group.legs[0].lots * lot * spec.lots_multiplier(symbol)
        share = (first_leg_qty if first_leg_qty is not None else leg_qty[0]) / full if full else 1.0
        return float(config.margin_per_structure[structure]) * spec.lots_multiplier(symbol) * share
    return None


# run
def run_backtest(strategy: dict, date_from: str, date_to: str, symbols: Optional[Sequence[str]] = None, rates: Optional[dict] = None,
                 progress: Optional[Callable[[int, int, str], None]] = None, should_stop: Optional[Callable[[], bool]] = None) -> dict:
    spec = parse_strategy(strategy)
    clean_rates = validate_rates(rates or DEFAULT_COST_RATES)
    if date_from > date_to:
        raise ValueError("From date must not be after To date")
    wanted = list(symbols) if symbols else [item.symbol for item in spec.symbols]
    spec = with_symbols(spec, wanted)
    if not wanted:
        raise ValueError("Select at least one symbol")

    def report(done: int, total: int, message: str) -> None:
        if should_stop and should_stop():
            raise BacktestCancelled()
        if progress:
            progress(done, total, message)

    report(0, 1, "Checking data")
    manifests = preflight(wanted, date_from, date_to, lambda text: report(0, 1, text))
    if spec.orb and spec.orb.instrument == "future":
        lacking = [f"{symbol} futures candles in data/futures" for symbol in wanted if not manifests[symbol].get("has_futures")]
        if lacking:
            raise DataNotFound("Data not found", lacking)
    plans ={symbol: plan_symbol(spec, symbol, manifests[symbol], date_from, date_to) for symbol in wanted}
    episodes = [(symbol, expiry, days) for symbol in wanted for expiry, days in sorted(plans[symbol].items())]
    if not episodes:
        raise DataNotFound("Data not found", ["No trading day in the selected dates matches this strategy's expiry and entry-day rules"])

    active: Dict[str, List[str]] = {}
    for symbol, _, days in episodes:
        for day in days:
            active.setdefault(day, []).append(symbol)
    share_all = {day: (1.0 / len(names) if spec.multi_symbol == "portfolio" else 1.0) for day, names in active.items()}

    books: List[Book] = []
    capital_parts: Dict[Tuple[str, str], float] = {}
    deciders: Dict[str, Decider] = {}
    try:
        for number, (symbol, expiry, planned) in enumerate(episodes):
            report(number, len(episodes), f"Simulating {symbol} {expiry}")
            for day in planned:
                capital_parts[(symbol, day)] = day_capital(spec, symbol, expiry, share_all[day])
            days = episode_days(spec, manifests[symbol], expiry, planned)
            market = build_market(symbol, expiry, days, manifests[symbol]) if days else None
            if market is not None:
                if spec.dynamic and symbol not in deciders:
                    deciders[symbol] = build_decider(spec)
                books.append(Book(market, spec, planned, share_all, clean_rates, deciders.get(symbol), manifests[symbol]["trading_days"]))
    finally:
        for decider in deciders.values():
            decider.close()

    report(len(episodes), len(episodes), "Applying daily limits")
    in_range = {d for symbol in wanted for d in manifests[symbol]["trading_days"] if date_from <= d <= date_to}
    all_days = sorted({d for book in books for d in book.days} | set(active) | in_range)
    scopes = [wanted] if spec.multi_symbol == "portfolio" else [[s] for s in wanted]
    daily_rows = []
    for day in all_days:
        pnl = drawdown = capital = 0.0
        limit_hit = False
        for scope in scopes:
            members = [b for b in books if b.symbol in scope and day in b.days]
            parts = [capital_parts.get((s, day), 0.0) for s in scope]
            scope_capital = (max(parts) if spec.capital is not None else sum(parts))
            grid = np.zeros(GRID_MINUTES)
            for book in members:
                grid = grid + book.day_grid(day)
            if scope is scopes[0]:
                margin = np.zeros(GRID_MINUTES)
            if spec.daily_limit_pct and scope_capital > 0:
                level = -spec.daily_limit_pct / 100.0 * scope_capital
                hits = np.flatnonzero(grid <= level)
                if hits.size:
                    limit_hit = True
                    for book in members:
                        book.apply_daily_limit(book.grid_to_minute(day, int(hits[0])))
                    grid = np.zeros(GRID_MINUTES)
                    for book in members:
                        grid = grid + book.day_grid(day)
            pnl += float(grid[-1])
            drawdown += float(min(grid.min(), 0.0))
            capital += scope_capital
            for book in members:
                blocked = book.margin_grid(day)
                margin = None if margin is None or blocked is None else margin + blocked
        daily_rows.append({"date": day, "pnl": pnl, "capital": capital, "limit_hit": limit_hit, "intraday_max_dd": drawdown,
                           "margin_peak": None if margin is None else float(margin.max())})

    trades, legs, skips = [], [], []
    next_id = 1
    ordered = sorted(books, key=lambda b: (b.days[0], b.symbol))
    for book in ordered:
        rows, leg_rows, next_id = book.records(next_id)
        trades.extend(rows)
        legs.extend(leg_rows)
        skips.extend(book.skips)
    trades_df = pd.DataFrame(trades)
    if not trades_df.empty:
        trades_df = trades_df.sort_values(["signal_ts", "symbol", "structure"]).reset_index(drop=True)
    daily_df = pd.DataFrame(daily_rows)
    counts = trades_df.groupby("date").size() if not trades_df.empty else pd.Series(dtype=int)
    daily_df["entries"] = daily_df["date"].map(counts).fillna(0).astype(int)
    metrics = compute_metrics(daily_df, trades_df, spec.risk_free_pct)
    metrics["margin_basis"] = "estimated" if any(book.entries and book.margin_estimated for book in books) else "strategy"
    return {
        "strategy": spec.name, "date_from": date_from, "date_to": date_to, "symbols": wanted, "cost_rates": clean_rates,
        "metrics": metrics,
        "daily": daily_df, "trades": trades_df, "legs": pd.DataFrame(legs), "skips": pd.DataFrame(skips),
    }

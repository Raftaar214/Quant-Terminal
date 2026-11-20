"""Paper forward testing on live ticks.

Every tick is processed as it arrives and the same rules as the backtest are applied:
  * per-leg stops and moved stops trigger on the tick that reaches them
  * signals, combined stops, targets, delta exits and daily limits are decided at a minute close
  * orders decided at a minute close fill on the first tick of a later minute

All fills are simulated. Brokers are reached only through read-only market data calls, so no
order can reach a broker account.
"""
from __future__ import annotations

import json
import queue
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from . import black76, legs, secure_store
from .brokers import AuthError, Broker, BrokerError, create_broker
from .brokers.base import Instruments
from .config import expiry_close, instruments, last_bar, load_settings, lot_size, runtime_dir
from .costs import order_cost, slipped, validate_rates
from .deciders import Bar, DayInfo, Enter, ExitAll, build_decider
from .engine import FRESH_MINUTES, day_capital, estimate_margin, parity_forward, position_margin
from .selectors import ChainView, select_strikes
from .strategy_spec import SpecError, StrategySpec, StrikeRule, from_minutes, parse_strategy, to_minutes, with_symbols

IST = timezone(timedelta(hours=5, minutes=30))
MAX_EVENTS = 300
SAVE_SECONDS = 1.0
FEED_SILENT_SECONDS = 20.0
QUOTE_FRESH_SECONDS = 30.0


def now_ist() -> datetime:
    return datetime.now(IST).replace(tzinfo=None)


def _hhmm(moment: datetime) -> str:
    return moment.strftime("%H:%M")


def _minute(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


def business_days_between(start: str, end: str) -> int:
    return int(np.busday_count(start, end))


class LiveMarket:
    """Latest prices for one symbol and expiry, built only from ticks."""

    def __init__(self, listing: Instruments):
        self.symbol, self.expiry, self.spot_key = listing.symbol, listing.expiry, listing.spot_key
        self.strikes = np.array(sorted({strike for strike, _ in listing.contracts}), dtype=float)
        self.k = len(self.strikes)
        self.keys: Dict[str, int] = {}
        for (strike, kind), key in listing.contracts.items():
            self.keys[key] = int(np.searchsorted(self.strikes, strike)) + (self.k if kind == "PE" else 0)
        self.last = np.full(2 * self.k, np.nan)
        self.high = np.full(2 * self.k, np.nan)
        self.tick_minute = np.full(2 * self.k, -1e12)
        self.spot = self.spot_high = self.spot_low = float("nan")

    def col(self, kind: str, strike: float) -> Optional[int]:
        at = int(np.searchsorted(self.strikes, strike))
        if at >= self.k or self.strikes[at] != strike:
            return None
        return at + (self.k if kind == "PE" else 0)

    def on_option(self, col: int, price: float, moment: datetime) -> None:
        self.last[col] = price
        self.high[col] = price if not np.isfinite(self.high[col]) else max(self.high[col], price)
        self.tick_minute[col] = moment.timestamp() / 60.0

    def on_spot(self, price: float) -> None:
        self.spot = price
        self.spot_high = price if not np.isfinite(self.spot_high) else max(self.spot_high, price)
        self.spot_low = price if not np.isfinite(self.spot_low) else min(self.spot_low, price)

    def reset_bar(self) -> None:
        self.high[:] = np.nan
        self.spot_high = self.spot_low = self.spot


class LiveBar(Bar):
    """A closed minute built from live ticks. It offers the same values as a historical bar."""

    def __init__(self, market: LiveMarket, closed: datetime, spec: StrategySpec):
        self.market, self.spec = market, spec
        self.time, self.minute = _hhmm(closed), closed.hour * 60 + closed.minute
        self.spot, self.spot_high, self.spot_low = market.spot, market.spot_high, market.spot_low
        k = market.k
        fresh = (closed.timestamp() / 60.0 + 1.0 - market.tick_minute) <= FRESH_MINUTES + 1
        self.prices = np.where(fresh, market.last, np.nan)
        parity = float(parity_forward(self.prices[None, :], np.isfinite(self.prices)[None, :], market.strikes)[0])
        self.forward = parity if np.isfinite(parity) else self.spot
        reference = self.spot if spec.atm_source == "spot" else self.forward
        near = market.strikes[np.abs(market.strikes - reference) <= 0.03 * reference] if np.isfinite(reference) else np.array([])
        gaps = np.diff(near)
        self.step = float(gaps.min()) if gaps.size else float(instruments()[market.symbol]["strike_step"])
        self.atm = float(np.floor(reference / self.step + 0.5) * self.step) if np.isfinite(reference) else float("nan")
        close = expiry_close(market.symbol, market.expiry)
        expiry_at = datetime.fromisoformat(f"{market.expiry}T{close}:00")
        self.years = max((expiry_at - (closed + timedelta(minutes=1))).total_seconds(), 1.0) / (365.0 * 86400)
        at = market.col("CE", self.atm) if np.isfinite(self.atm) else None
        self.straddle = float(self.prices[at] + self.prices[at + k]) if at is not None else float("nan")
        vols = [] if at is None else [black76.implied_vol(self.prices[at], self.forward, self.atm, self.years, True), black76.implied_vol(self.prices[at + k], self.forward, self.atm, self.years, False)]
        finite = [float(v) for v in vols if np.isfinite(v)]
        self.atm_iv = float(np.mean(finite)) if finite else float("nan")

    def last(self, kind: str, strike: float) -> float:
        col = self.market.col(kind, strike)
        return float(self.prices[col]) if col is not None else float("nan")

    def high(self, kind: str, strike: float) -> float:
        col = self.market.col(kind, strike)
        return float(self.market.high[col]) if col is not None else float("nan")

    def _deltas(self, kind: str) -> np.ndarray:
        k, side = self.market.k, 0 if kind == "CE" else self.market.k
        vols = black76.implied_vol(self.prices[side:side + k], self.forward, self.market.strikes, self.years, kind == "CE")
        return black76.delta(self.forward, self.market.strikes, self.years, vols, kind == "CE")

    def delta(self, kind: str, strike: float) -> float:
        col = self.market.col(kind, strike)
        return float("nan") if col is None else float(self._deltas(kind)[col % self.market.k])

    def select(self, kind: str, rule: StrikeRule) -> Optional[float]:
        k, side = self.market.k, 0 if kind == "CE" else self.market.k
        one = lambda value: np.array([value], dtype=float)
        deltas = self._deltas(kind)[None, :] if rule.rule == "delta" else np.full((1, k), np.nan)
        view = ChainView(self.market.strikes, self.prices[side:side + k][None, :], deltas, one(self.atm), one(self.step), one(self.straddle), one(self.atm_iv), one(self.forward))
        chosen = int(select_strikes(view, kind, rule)[0])
        return None if chosen < 0 else float(self.market.strikes[chosen])


class PaperSession:
    def __init__(self, strategy: dict, symbols: List[str], rates: dict, state: Optional[dict] = None):
        self.strategy, self.symbols = strategy, symbols
        self.spec: StrategySpec = with_symbols(parse_strategy(strategy), symbols)
        if self.spec.orb and self.spec.orb.instrument == "future":
            raise SpecError("Live paper testing supports ORB on options. Choose short option or long option.")
        self.rates = validate_rates(rates)
        self.state: Dict[str, Any] = state or {"next_id": 1, "day": None, "done": [], "pending": [], "open": [], "closed": [], "events": [], "limit_hit": False,
                                               "realized_today": 0.0, "daily": {}, "last_tick": None, "ticks": 0, "spot": {}, "closed_through": None}
        self.markets: Dict[Tuple[str, str], LiveMarket] = {}
        self.routes: Dict[str, List[Tuple[LiveMarket, Optional[int]]]] = {}
        self.allowed: Dict[str, str] = {}
        self.deciders: Dict[str, Any] = {}
        self.dirty = False

    # day setup
    def log(self, moment: datetime, kind: str, text: str) -> None:
        self.state["events"].append({"ts": moment.isoformat(timespec="seconds"), "kind": kind, "text": text})
        del self.state["events"][:-MAX_EVENTS]
        self.dirty = True

    def _expiry_for(self, day: str, expiries: List[str]) -> Optional[str]:
        future = [e for e in sorted(expiries) if e >= day]
        if not future:
            return None
        if self.spec.expiry_which == "current_month":
            month = future[0][:7]
            return [e for e in future if e[:7] == month][-1]
        index = 1 if self.spec.expiry_which == "next_week" else 0
        return future[index] if index < len(future) else None

    def _entry_allowed(self, day: str, expiry: str) -> bool:
        spec = self.spec
        if spec.weekdays and datetime.fromisoformat(day).weekday() not in spec.weekdays:
            return False
        if spec.calendar_days_before_expiry is not None:
            days_left = (datetime.fromisoformat(expiry) - datetime.fromisoformat(day)).days
            taken = any(p["expiry"] == expiry for p in self.state["open"] + self.state["closed"] + self.state["pending"])
            return days_left <= spec.calendar_days_before_expiry and not taken
        return not spec.entry_dte or business_days_between(day, expiry) in spec.entry_dte

    def prepare_day(self, moment: datetime, broker: Broker) -> List[str]:
        """Load today's contracts and return the feed keys to subscribe to."""
        state, day = self.state, moment.date().isoformat()
        if state["day"] != day:
            if state["day"] is not None:
                state["daily"][state["day"]] = round(state["realized_today"], 2)
            state.update(day=day, done=[], pending=[], limit_hit=False, realized_today=0.0)
        self.allowed, self.markets, self.routes = {}, {}, {}
        wanted = {(p["symbol"], p["expiry"]) for p in state["open"]}
        for symbol in self.symbols:
            expiry = self._expiry_for(day, broker.expiries(symbol))
            if expiry is None:
                self.log(moment, "skip", f"{symbol}: the broker listed no future expiry")
                continue
            wanted.add((symbol, expiry))
            if self._entry_allowed(day, expiry):
                self.allowed[symbol] = expiry
        keys: List[str] = []
        for symbol, expiry in sorted(wanted):
            market = LiveMarket(broker.instruments(symbol, expiry))
            self.markets[(symbol, expiry)] = market
            self.routes.setdefault(market.spot_key, []).append((market, None))
            for key, col in market.keys.items():
                self.routes.setdefault(key, []).append((market, col))
            keys += [market.spot_key] + list(market.keys)
        share = self._share(len(self.allowed))
        parts = [day_capital(self.spec, s, e, share) for s, e in self.allowed.items()]
        state["capital_today"] = (max(parts) if self.spec.capital is not None else sum(parts)) if parts else 0.0
        if self.spec.dynamic:
            for symbol, expiry in self.allowed.items():
                self.deciders.setdefault(symbol, build_decider(self.spec))
                self.deciders[symbol].start_day(DayInfo(day, symbol, expiry, business_days_between(day, expiry), float(lot_size(symbol, expiry))))
        state["closed_through"] = max(state.get("closed_through") or "", (_minute(moment) - timedelta(minutes=1)).isoformat())
        self.dirty = True
        return sorted(set(keys))

    def _share(self, active: int) -> float:
        return 1.0 / active if self.spec.multi_symbol == "portfolio" and active > 0 else 1.0

    # ticks
    def on_tick(self, moment: datetime, key: str, price: float) -> None:
        routes = self.routes.get(key)
        if not routes or not price > 0:
            return
        self.advance(moment)        # finish the previous minute before this tick starts a new one
        self.state["ticks"] += 1
        self.state["last_tick"] = moment.isoformat(timespec="seconds")
        for market, col in routes:
            if col is None:
                market.on_spot(price)
                self.state["spot"][market.symbol] = price
                continue
            market.on_option(col, price, moment)
            self._tick_entries(moment, market, col, price)
            self._tick_exits(moment, market, col, price)

    def _leg_key(self, market: LiveMarket, leg: dict) -> Optional[int]:
        return market.col(leg["type"], leg["strike"])

    def _tick_entries(self, moment: datetime, market: LiveMarket, col: int, price: float) -> None:
        spec, done = self.spec, []
        for item in self.state["pending"]:
            if (item["symbol"], item["expiry"]) != (market.symbol, market.expiry) or moment < datetime.fromisoformat(item["fill_after"]):
                continue
            for leg in item["legs"]:
                if "entry" not in leg and self._leg_key(market, leg) == col:
                    is_buy = leg["action"] == "BUY"
                    leg["entry"] = float(slipped(price, is_buy, spec.slippage_pct, spec.slippage_min_points))
                    leg["last"] = price
                    leg["entry_ts"] = moment.isoformat(timespec="seconds")
                    leg["entry_cost"] = float(order_cost(leg["entry"], leg["qty"], is_buy, "options", self.rates)) + spec.brokerage_per_order
            if all("entry" in leg for leg in item["legs"]):
                done.append(item)
        for item in done:
            self.state["pending"].remove(item)
            self.state["open"].append({**item, "id": self.state["next_id"], "fill_ts": moment.isoformat(timespec="seconds")})
            self.state["next_id"] += 1
            self.state["realized_today"] -= sum(leg["entry_cost"] for leg in item["legs"])
            self.log(moment, "entry", f"{item['symbol']} paper entry: " + ", ".join(f"{l['action']} {l['strike']:g}{l['type']} @ {l['entry']:.2f}" for l in item["legs"]))

    def _stop_level(self, position: dict, leg: dict) -> Tuple[Optional[float], str]:
        spec = self.spec
        multiple = position.get("stop_multiple") or (spec.stop_multiplier if spec.stop_mode == "per_leg" else None)
        if multiple is None or leg["action"] != "SELL":
            return None, "stop"
        level, reason = leg["entry"] * multiple, "stop"
        if leg.get("moved"):
            moved = leg["entry"] * spec.move_to_pct / 100.0
            if moved < level:
                level, reason = moved, "moved_stop"
        return level, reason

    def _tick_exits(self, moment: datetime, market: LiveMarket, col: int, price: float) -> None:
        for position in self.state["open"]:
            if (position["symbol"], position["expiry"]) != (market.symbol, market.expiry):
                continue
            for leg in position["legs"]:
                if "exit" in leg or self._leg_key(market, leg) != col:
                    continue
                if leg["last"] != price:
                    leg["last"] = price
                    self.dirty = True        # save the new LTP so every page sees it, not only at the minute close
                order = leg.get("exit_order")
                if order and moment >= datetime.fromisoformat(order["after"]):
                    self._close_leg(moment, leg, price, order["reason"])
                    continue
                level, reason = self._stop_level(position, leg)
                if level is not None and price >= level:
                    self._close_leg(moment, leg, price, reason)
        self._archive(moment)

    def _close_leg(self, moment: datetime, leg: dict, price: float, reason: str, settled: bool = False) -> None:
        spec = self.spec
        is_buy = leg["action"] == "BUY"
        fill = price if settled else float(slipped(price, not is_buy, spec.slippage_pct, spec.slippage_min_points))
        cost = 0.0 if settled else float(order_cost(fill, leg["qty"], not is_buy, "options", self.rates)) + spec.brokerage_per_order
        leg.update(exit=fill, exit_ts=moment.isoformat(timespec="seconds"), reason=reason, exit_cost=cost, pnl=(1 if is_buy else -1) * (fill - leg["entry"]) * leg["qty"])
        leg.pop("exit_order", None)
        self.state["realized_today"] += leg["pnl"] - cost
        self.dirty = True

    def _archive(self, moment: datetime) -> None:
        still = []
        for position in self.state["open"]:
            if all("exit" in leg for leg in position["legs"]):
                gross = sum(l["pnl"] for l in position["legs"])
                costs = sum(l["entry_cost"] + l["exit_cost"] for l in position["legs"])
                reasons = list(dict.fromkeys(l["reason"] for l in sorted(position["legs"], key=lambda x: x["exit_ts"])))
                self.state["closed"].append({**position, "exit_ts": moment.isoformat(timespec="seconds"), "exit_reason": "+".join(reasons),
                                             "gross_pnl": round(gross, 2), "costs": round(costs, 2), "net_pnl": round(gross - costs, 2)})
                self.log(moment, "exit", f"{position['symbol']} paper exit ({'+'.join(reasons)}): net {gross - costs:,.2f}")
            else:
                still.append(position)
        self.state["open"] = still

    # minute close
    def advance(self, moment: datetime) -> None:
        """Close every finished minute, in order."""
        if not self.state.get("closed_through"):
            return
        last = _minute(moment) - timedelta(minutes=1)
        current = datetime.fromisoformat(self.state["closed_through"])
        if last - current > timedelta(minutes=3):
            self.log(moment, "warning", f"No processing from {_hhmm(current)} to {_hhmm(last)}. Signals in that gap were missed.")
            current = last - timedelta(minutes=1)
        while current < last:
            current += timedelta(minutes=1)
            self._close_minute(current)
            self.state["closed_through"] = current.isoformat()

    def _session(self, symbol: str, day: str) -> Tuple[int, int]:
        item = instruments()[symbol]
        return to_minutes(item["session_open"]), to_minutes(last_bar(symbol, day))

    def _order_exit(self, position: dict, closed: datetime, reason: str) -> None:
        for leg in position["legs"]:
            if "exit" not in leg and "exit_order" not in leg:
                leg["exit_order"] = {"after": (closed + timedelta(minutes=1)).isoformat(), "reason": reason}

    def _sweep_stale_orders(self, closed: datetime) -> None:
        """A contract that did not trade during the fill minute exits at its last price, as in the backtest."""
        for position in self.state["open"]:
            for leg in position["legs"]:
                order = leg.get("exit_order")
                if order and closed >= datetime.fromisoformat(order["after"]):
                    self._close_leg(closed, leg, leg["last"], order["reason"])
                    leg["stale"] = True
        kept = []
        for item in self.state["pending"]:
            deadline = datetime.fromisoformat(item["fill_after"]) + timedelta(minutes=self.spec.fill_buffer_min - 1)
            if closed >= deadline:
                self.log(closed, "skip", f"{item['symbol']} {item['signal']}: no tick to fill every leg in time")
            else:
                kept.append(item)
        self.state["pending"] = kept

    def _close_minute(self, closed: datetime) -> None:
        spec, state, day, label = self.spec, self.state, closed.date().isoformat(), _hhmm(closed)
        self._sweep_stale_orders(closed)
        bars: Dict[Tuple[str, str], LiveBar] = {}
        for key, market in self.markets.items():
            first, last = self._session(market.symbol, day)
            if first <= closed.hour * 60 + closed.minute <= last:
                bars[key] = LiveBar(market, closed, spec)
        for position in list(state["open"]):
            bar = bars.get((position["symbol"], position["expiry"]))
            if bar is not None:
                self._manage(position, bar, closed)
        self._settle(closed, bars)
        self._daily_limit(closed)
        self._archive(closed)
        if not state["limit_hit"]:
            for key, bar in bars.items():
                symbol, expiry = key
                if self.allowed.get(symbol) == expiry:
                    self._decide(symbol, expiry, bar, closed)
        for market in self.markets.values():
            market.reset_bar()
        state["daily"][day] = round(state["realized_today"] + self.unrealized(), 2)
        self.dirty = True

    def _manage(self, position: dict, bar: LiveBar, closed: datetime) -> None:
        spec = self.spec
        for leg in position["legs"]:
            if "exit" in leg:
                continue
            price = bar.last(leg["type"], leg["strike"])
            if np.isfinite(price):
                leg["last"] = price
            if spec.move_after_decay_pct is not None and leg["action"] == "SELL" and leg["last"] <= leg["entry"] * (1 - spec.move_after_decay_pct / 100.0):
                leg["moved"] = True
            if spec.delta_exit_mode != "none" and leg["action"] == "SELL" and "exit_order" not in leg:
                size = abs(bar.delta(leg["type"], leg["strike"]))
                leg.setdefault("entry_delta", size)
                limit = spec.delta_exit_level / 100.0 if spec.delta_exit_mode == "level" else spec.delta_exit_multiple * leg["entry_delta"]
                if np.isfinite(size) and size >= limit:
                    leg["exit_order"] = {"after": (closed + timedelta(minutes=1)).isoformat(), "reason": "delta"}
        marks = [(l, l.get("exit", l["last"])) for l in position["legs"]]
        sold = sum(m * l["qty"] for l, m in marks if l["action"] == "SELL")
        base = sum(l["entry"] * l["qty"] for l in position["legs"] if l["action"] == "SELL")
        pnl = sum((1 if l["action"] == "BUY" else -1) * (m - l["entry"]) * l["qty"] for l, m in marks)
        credit = sum((-1 if l["action"] == "BUY" else 1) * l["entry"] * l["qty"] for l in position["legs"])
        reason = None
        if (spec.stop_mode == "combined" and base > 0 and sold >= spec.stop_multiplier * base) or (spec.stop_mode == "points" and pnl <= -spec.stop_amount) \
                or (spec.stop_mode == "credit_pct" and credit > 0 and pnl <= -spec.stop_pct * credit):
            reason = "stop"
        elif (spec.target_mode == "combined_decay" and base > 0 and sold <= spec.target_k * base) or (spec.target_mode == "credit_pct" and credit > 0 and pnl >= spec.target_pct * credit):
            reason = "target"
        sells = [l for l in position["legs"] if l["action"] == "SELL"]
        if reason is None and spec.stop_mode == "per_leg" and sells and all("exit" in l for l in sells):
            reason = "stop"
        next_label = from_minutes(bar.minute + 1)
        if reason is None and spec.exit_kind == "intraday" and next_label >= spec.intraday_at:
            reason = "time"
        if reason is None and spec.exit_kind == "hold_days" and business_days_between(position["date"], closed.date().isoformat()) >= spec.hold_days and next_label >= spec.exit_at:
            reason = "time"
        if reason:
            self._order_exit(position, closed, reason)

    def _settle(self, closed: datetime, bars: Dict[Tuple[str, str], LiveBar]) -> None:
        day, label = closed.date().isoformat(), _hhmm(closed)
        for position in self.state["open"]:
            symbol, expiry = position["symbol"], position["expiry"]
            cutoff = self.spec.settle_at or last_bar(symbol, expiry)
            if day < expiry or (day == expiry and label < cutoff):
                continue
            bar = bars.get((symbol, expiry))
            spot = bar.spot if bar is not None and np.isfinite(bar.spot) else self.state["spot"].get(symbol)
            for leg in position["legs"]:
                if "exit" in leg:
                    continue
                if spot is None:
                    self._close_leg(closed, leg, leg["last"], "expiry_no_price")
                else:
                    value = max(spot - leg["strike"], 0.0) if leg["type"] == "CE" else max(leg["strike"] - spot, 0.0)
                    self._close_leg(closed, leg, value, "expiry", settled=True)

    def unrealized(self) -> float:
        return float(sum((1 if l["action"] == "BUY" else -1) * (l["last"] - l["entry"]) * l["qty"] for p in self.state["open"] for l in p["legs"] if "exit" not in l))

    def _daily_limit(self, closed: datetime) -> None:
        limit, capital = self.spec.daily_limit_pct, self.state.get("capital_today", 0.0)
        if not limit or self.state["limit_hit"] or capital <= 0:
            return
        if self.state["realized_today"] + self.unrealized() <= -limit / 100.0 * capital:
            self.state["limit_hit"] = True
            self.state["pending"] = []
            for position in self.state["open"]:
                self._order_exit(position, closed, "daily_limit")
                for leg in position["legs"]:
                    if "exit_order" in leg:
                        leg["exit_order"]["reason"] = "daily_limit"
            self.log(closed, "limit", f"Daily loss limit of {limit:g}% reached. All paper positions close at the next tick.")

    def _queue_entry(self, symbol: str, expiry: str, closed: datetime, structure: int, legs: List[dict], stop_multiple: Optional[float] = None) -> None:
        self.state["pending"].append({"symbol": symbol, "expiry": expiry, "date": closed.date().isoformat(), "signal": _hhmm(closed), "structure": structure,
                                      "fill_after": (closed + timedelta(minutes=1)).isoformat(), "legs": legs, "stop_multiple": stop_multiple})

    def _decide(self, symbol: str, expiry: str, bar: LiveBar, closed: datetime) -> None:
        spec, label = self.spec, bar.time
        lot = lot_size(symbol, expiry) * spec.lots_multiplier(symbol) * self._share(len(self.allowed))
        if spec.exit_kind == "intraday" and from_minutes(bar.minute + 1) >= spec.intraday_at:
            return
        if spec.dynamic:
            for action in self.deciders[symbol].on_bar(bar):
                if isinstance(action, ExitAll):
                    for position in self.state["open"]:
                        if position["symbol"] == symbol:
                            self._order_exit(position, closed, action.reason)
                elif isinstance(action, Enter):
                    legs = [{"action": l.action, "type": l.kind, "strike": l.strike, "qty": l.lots * lot, "entry_delta": abs(bar.delta(l.kind, l.strike))} for l in action.legs]
                    self._queue_entry(symbol, expiry, closed, 0, legs, action.stop_multiple)
            return
        for number, group in enumerate(spec.groups):
            if label not in group.times:
                continue
            pct = bar.atm_iv * 100.0
            if (spec.iv_min is not None or spec.iv_max is not None) and (not np.isfinite(pct) or (spec.iv_min is not None and pct < spec.iv_min) or (spec.iv_max is not None and pct > spec.iv_max)):
                self.log(closed, "skip", f"{symbol} {label}: ATM IV filter")
                continue
            strikes = [bar.select(leg.type, leg.strike) for leg in group.legs]
            if any(k is None for k in strikes):
                self.log(closed, "skip", f"{symbol} {label}: no strike matched the rule")
                continue
            self._queue_entry(symbol, expiry, closed, number, [{"action": l.action, "type": l.type, "strike": k, "qty": l.lots * lot, "entry_delta": abs(bar.delta(l.type, k))} for l, k in zip(group.legs, strikes)])

    def stop(self, moment: datetime) -> None:
        for position in self.state["open"]:
            for leg in position["legs"]:
                if "exit" not in leg:
                    self._close_leg(moment, leg, leg["last"], "session_stopped")
        self.state["pending"] = []
        self._archive(moment)
        for decider in self.deciders.values():
            decider.close()
        self.log(moment, "stopped", "Forward test stopped")


# persistence and runner
def build_session(params: Dict[str, Any], state: Optional[dict] = None):
    """A strategy session, or a manual leg trade picked from the instrument file."""
    if params.get("kind") == "legs":
        return legs.LegSession(params["strategy"], params["cost_rates"], state)
    return PaperSession(params["strategy"], params["symbols"], params["cost_rates"], state)


def session_margin(params: Dict[str, Any], state: Dict[str, Any]) -> Dict[str, Optional[float]]:
    if params.get("kind") == "legs":
        return legs.margin_status(params["strategy"], state)
    return margin_status(params["strategy"], params["symbols"], state)


def _db() -> sqlite3.Connection:
    con = sqlite3.connect(runtime_dir() / "app.db", timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE IF NOT EXISTS forward_sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, broker TEXT NOT NULL,
                   status TEXT NOT NULL, message TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, params_json TEXT NOT NULL, state_json TEXT NOT NULL)""")
    return con


def _save(session_id: int, session: PaperSession, status: str, message: str = "") -> None:
    with _db() as con:
        con.execute("UPDATE forward_sessions SET status=?, message=?, updated_at=?, state_json=? WHERE id=?",
                    (status, message, now_ist().isoformat(timespec="seconds"), json.dumps(session.state), session_id))
    session.dirty = False


class ForwardManager:
    """Receives ticks from the broker feed and hands each one to every running paper test, in order."""

    def __init__(self, broker_factory: Optional[Callable[[str], Broker]] = None, clock: Callable[[], datetime] = now_ist):
        self.broker_factory = broker_factory or (lambda name: create_broker(name, secure_store.credentials(name)))
        self.clock = clock
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None
        self._brokers: Dict[str, Broker] = {}
        self._feeds: Dict[str, Any] = {}
        self._feed_status: Dict[str, str] = {}
        self._last_tick: Dict[str, float] = {}
        self._ticks: "queue.Queue[Tuple[str, str, float, datetime]]" = queue.Queue()
        self._sessions: Dict[int, Tuple[PaperSession, str]] = {}
        self._status: Dict[int, Tuple[str, str]] = {}
        self._saved_at: Dict[int, float] = {}
        self._retry_at: Dict[int, float] = {}
        # latest last price, best bid and best ask of every streamed instrument, updated on each tick
        self._quotes: Dict[Tuple[str, str], Dict[str, Optional[float]]] = {}
        self._snapshot_at: Dict[Tuple[str, str], float] = {}
        self._snapshot_error: Dict[str, str] = {}
        self._changed = threading.Condition()
        # who needs which instruments streamed, per broker: "session:<id>" for a forward test, "quotes:<n>" for an open
        # strategy builder page. The feed streams the union; an instrument nobody needs any more is unsubscribed.
        self._owners: Dict[str, Dict[str, set]] = {}
        self._version = 0

    def start(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="forward-test", daemon=True)
            self._thread.start()

    def shutdown(self) -> None:
        self._stop.set()
        for feed in self._feeds.values():
            feed.stop()
        with self._lock:
            for session_id, (session, _) in self._sessions.items():
                self._persist(session_id, session)

    def forget_broker(self, name: str) -> None:
        with self._lock:
            self._brokers.pop(name, None)
            feed = self._feeds.pop(name, None)
            if feed is not None:
                feed.stop()

    def _loop(self) -> None:
        self._load_sessions()
        while not self._stop.is_set():
            self.pump(block=0.25)

    def _load_sessions(self) -> None:
        with self._lock, _db() as con:
            for row in con.execute("SELECT * FROM forward_sessions WHERE status IN ('running','waiting')").fetchall():
                params = json.loads(row["params_json"])
                self._sessions[row["id"]] = (build_session(params, json.loads(row["state_json"])), row["broker"])
                self._status[row["id"]] = ("waiting", "")

    def _broker(self, name: str) -> Broker:
        if name not in self._brokers:
            self._brokers[name] = self.broker_factory(name)
        return self._brokers[name]

    def _feed(self, name: str):
        if name not in self._feeds:
            def on_ticks(ticks):
                stamp = self.clock()
                self._last_tick[name] = time.monotonic()
                for tick in ticks:
                    key, price = tick[0], tick[1]
                    entry = self._quotes.setdefault((name, key), {})
                    entry["ltp"], entry["at"] = price, time.monotonic()
                    if len(tick) >= 4:
                        entry["bid"], entry["ask"] = tick[2], tick[3]
                    self._ticks.put((name, key, price, stamp))
                self._bump()

            def on_status(text):
                self._feed_status[name] = text

            self._feeds[name] = self._broker(name).tick_feed(on_ticks, on_status)
            self._feeds[name].start()
        return self._feeds[name]

    def _bump(self) -> None:
        """Wake every page waiting for new prices."""
        with self._changed:
            self._version += 1
            self._changed.notify_all()

    def wait_change(self, version: int, timeout: float = 1.0) -> int:
        """Block until a tick arrives after `version` (or the timeout passes) and return the new version."""
        with self._changed:
            self._changed.wait_for(lambda: self._version != version, timeout)
            return self._version

    def _snapshot(self, name: str, keys: List[str]) -> None:
        """One read-only quote request for instruments the feed has not priced yet, so a closed market still shows
        its last bid, ask and LTP. After that every value comes from the live feed."""
        now = time.monotonic()
        with self._lock:
            missing = [k for k in keys if "bid" not in self._quotes.get((name, k), {}) and now - self._snapshot_at.get((name, k), -1e9) > 60.0]
            for key in missing:
                self._snapshot_at[(name, key)] = now
            broker = self._brokers.get(name)
        if not missing or broker is None:
            return
        try:
            fetched = broker.quotes(missing)
            self._snapshot_error.pop(name, None)
        except (BrokerError, AuthError) as exc:
            self._snapshot_error[name] = str(exc)
            return
        for key, values in fetched.items():
            entry = self._quotes.setdefault((name, key), {})
            for field in ("ltp", "bid", "ask"):
                entry.setdefault(field, values.get(field))
            entry.setdefault("at", now)
        self._bump()

    def _apply(self, name: str) -> None:
        feed = self._feeds.get(name)
        if feed is None:
            return
        wanted = set().union(*self._owners.get(name, {}).values()) if self._owners.get(name) else set()
        if hasattr(feed, "set_keys"):
            feed.set_keys(wanted)
        else:
            feed.subscribe(wanted)

    def claim(self, name: str, owner: str, keys) -> None:
        """Set the instruments one owner needs streamed; the feed subscribes the new ones and drops what nobody needs."""
        with self._lock:
            self._feed(name)
            self._owners.setdefault(name, {})[owner] = {k for k in keys if k}
            self._apply(name)

    def release(self, owner: str) -> None:
        """The owner no longer needs any instrument (page closed, test stopped or deleted)."""
        with self._lock:
            for name, owners in self._owners.items():
                if owners.pop(owner, None) is not None:
                    self._apply(name)

    def streamed(self, name: str) -> set:
        with self._lock:
            owners = self._owners.get(name) or {}
            return set().union(*owners.values()) if owners else set()

    def watch(self, name: str, keys: List[str], owner: str = "quotes") -> Dict[str, Dict[str, Optional[float]]]:
        """Stream exactly these instruments for one owner (a strategy builder page) and return their latest values."""
        keys = list(dict.fromkeys(k for k in keys if k))
        self.claim(name, owner, keys)
        self._snapshot(name, keys)
        return self.quotes_for(name, keys)

    def quotes_for(self, name: str, keys: List[str]) -> Dict[str, Dict[str, Optional[float]]]:
        return {key: {field: self._quotes.get((name, key), {}).get(field) for field in ("ltp", "bid", "ask")} for key in keys}

    def feed_message(self, name: str) -> str:
        return self._snapshot_error.get(name, "")

    def feed_state(self, name: str) -> str:
        return self._feed_status.get(name, "connecting")

    def _market_open(self, moment: datetime) -> bool:
        if moment.weekday() >= 5:
            return False
        minute = moment.hour * 60 + moment.minute
        day = moment.date().isoformat()
        first = min(to_minutes(v["session_open"]) for v in instruments().values())
        last = max(to_minutes(last_bar(symbol, day)) for symbol in instruments())
        return first - 1 <= minute <= last + 1

    def _persist(self, session_id: int, session: PaperSession) -> None:
        status, message = self._status.get(session_id, ("waiting", ""))
        _save(session_id, session, status, message)
        self._saved_at[session_id] = time.monotonic()

    def _fail(self, session_id: int, session: PaperSession, moment: datetime, exc: Exception) -> None:
        session.log(moment, "error", str(exc))
        self._status[session_id] = ("error", str(exc))
        self._persist(session_id, session)
        self._sessions.pop(session_id, None)
        self.release(f"session:{session_id}")

    def pump(self, block: float = 0.0) -> None:
        """Process waiting ticks, then run time-based work for every session."""
        try:
            item = self._ticks.get(timeout=block) if block else self._ticks.get_nowait()
        except queue.Empty:
            item = None
        with self._lock:
            while item is not None:
                name, key, price, stamp = item
                for session_id, (session, broker) in list(self._sessions.items()):
                    if broker == name:
                        try:
                            session.on_tick(stamp, key, price)
                        except Exception as exc:  # a faulty strategy stops only its own test
                            self._fail(session_id, session, stamp, exc)
                try:
                    item = self._ticks.get_nowait()
                except queue.Empty:
                    item = None
                    self._bump()          # sessions have taken in these ticks, so pages can show the new LTP and P&L
            moment = self.clock()
            for session_id, (session, broker) in list(self._sessions.items()):
                self._housekeep(session_id, session, broker, moment)

    def _housekeep(self, session_id: int, session: PaperSession, broker: str, moment: datetime) -> None:
        try:
            if not self._market_open(moment):
                self._status[session_id] = ("waiting", "Market closed")
            else:
                day = moment.date().isoformat()
                if (session.state["day"] != day or not session.markets) and time.monotonic() >= self._retry_at.get(session_id, 0.0):
                    keys = session.prepare_day(moment, self._broker(broker))
                    self.claim(broker, f"session:{session_id}", keys)
                    self._status[session_id] = ("running", "")
                    session.log(moment, "feed", f"Subscribed to {len(keys)} live instruments")
                if session.markets:
                    session.advance(moment)
                    silent = time.monotonic() - self._last_tick.get(broker, time.monotonic())
                    feed = self._feed_status.get(broker, "connecting")
                    message = "" if silent < FEED_SILENT_SECONDS and feed == "connected" else f"Live ticks are not arriving ({feed}). Paper fills wait for the next tick."
                    self._status[session_id] = ("running", message)
        except AuthError as exc:
            self.forget_broker(broker)
            self._fail(session_id, session, moment, exc)
            return
        except BrokerError as exc:
            self._retry_at[session_id] = time.monotonic() + 15.0
            self._status[session_id] = ("running" if session.markets else "waiting", f"Live prices unavailable: {exc}")
        except Exception as exc:  # a faulty strategy stops only its own test
            self._fail(session_id, session, moment, exc)
            return
        if getattr(session, "finished", False):
            # a manual leg trade ends once every leg has exited
            self._status[session_id] = ("stopped", "")
            self._persist(session_id, session)
            self._sessions.pop(session_id, None)
            self.release(f"session:{session_id}")
            return
        if session.dirty and time.monotonic() - self._saved_at.get(session_id, 0.0) >= SAVE_SECONDS:
            self._persist(session_id, session)

    def broker(self, name: str) -> Broker:
        with self._lock:
            return self._broker(name)

    def create(self, name: str, broker: str, strategy: dict, symbols: List[str], rates: dict, strategy_id: Optional[str] = None, kind: str = "strategy") -> int:
        params = {"strategy": strategy, "symbols": symbols, "cost_rates": rates, "strategy_id": strategy_id, "kind": kind}
        session = build_session(params)
        client = self._broker(broker)
        client.test_connection()
        moment = self.clock()
        stamp = moment.isoformat(timespec="seconds")
        session.log(moment, "started", f"Paper forward test started on {client.label} live ticks. No order is sent to the broker.")
        if kind == "legs":
            # execute against the streamed order book; ask the quote service only for legs the feed has not priced yet
            keys = [l["key"] for l in strategy["legs"]]
            book = self.quotes_for(broker, keys)
            # a book not updated in the last QUOTE_FRESH_SECONDS (no tick yet, or left from earlier) is asked for again
            fresh = lambda k: time.monotonic() - self._quotes.get((broker, k), {}).get("at", -1e9) <= QUOTE_FRESH_SECONDS
            missing = [k for k in keys if not fresh(k) or (book[k]["bid"] is None and book[k]["ask"] is None)]
            if missing:
                try:
                    book.update(client.quotes(missing))
                except (BrokerError, AuthError) as exc:
                    session.log(moment, "waiting", f"Bid and ask unavailable ({exc}); legs fill at their first live price")
            session.fill_from_quotes(moment, book)
        with self._lock, _db() as con:
            session_id = con.execute("INSERT INTO forward_sessions (name, broker, status, created_at, updated_at, params_json, state_json) VALUES (?, ?, 'waiting', ?, ?, ?, ?)",
                                     (name, broker, stamp, stamp, json.dumps(params), json.dumps(session.state))).lastrowid
            self._sessions[session_id] = (session, broker)
            self._status[session_id] = ("waiting", "")
        return session_id

    def stop_session(self, session_id: int) -> bool:
        with self._lock:
            item = self._sessions.pop(session_id, None)
            self.release(f"session:{session_id}")
            if item is None:
                with _db() as con:
                    row = con.execute("SELECT * FROM forward_sessions WHERE id=?", (session_id,)).fetchone()
                if row is None:
                    return False
                session = build_session(json.loads(row["params_json"]), json.loads(row["state_json"]))
            else:
                session = item[0]
            session.stop(self.clock())
            self._status[session_id] = ("stopped", "")
            _save(session_id, session, "stopped", "")
            return True

    def delete_session(self, session_id: int) -> bool:
        """Remove a forward test and all its paper trades from the database. A running test stops first."""
        with self._lock:
            self._sessions.pop(session_id, None)
            self.release(f"session:{session_id}")
            for store in (self._status, self._saved_at, self._retry_at):
                store.pop(session_id, None)
            with _db() as con:
                return con.execute("DELETE FROM forward_sessions WHERE id=?", (session_id,)).rowcount > 0

    def live_status(self, session_id: int) -> Optional[Tuple[str, str]]:
        return self._status.get(session_id) if session_id in self._sessions else None

    def _open_leg_keys(self, session) -> Dict[str, str]:
        """Live instrument key of every open leg, by the leg id the page uses (position id - leg number)."""
        out: Dict[str, str] = {}
        for position in session.state["open"]:
            market = None if getattr(session, "kind", "") == "legs" else session.markets.get((position["symbol"], position["expiry"]))
            reverse = {col: key for key, col in market.keys.items()} if market is not None else {}
            for number, leg in enumerate(position["legs"]):
                if "exit" in leg:
                    continue
                key = leg.get("key")
                if key is None and market is not None:
                    key = reverse.get(market.col(leg["type"], leg["strike"]))
                if key:
                    out[f"{position['id']}-{number}"] = key
        return out

    def live_quotes(self, session_id: int) -> Dict[str, Any]:
        """Best bid and ask of the open legs, as streamed by the live feed with every tick."""
        with self._lock:
            item = self._sessions.get(session_id)
            if item is None:
                return {"depth": {}, "depth_error": ""}
            session, name = item
            keys = self._open_leg_keys(session)
        if keys:
            self._snapshot(name, sorted(set(keys.values())))
        depth = {leg: [self._quotes.get((name, key), {}).get("bid"), self._quotes.get((name, key), {}).get("ask")] for leg, key in keys.items()}
        known = any(bid is not None or ask is not None for bid, ask in depth.values())
        error = self._snapshot_error.get(name, "")
        return {"depth": depth, "depth_error": f"Bid and ask unavailable: {error}" if error and not known else ""}

    def live_snapshot(self, session_id: int) -> Optional[Dict[str, Any]]:
        """Latest prices of a running test, read from memory so the page sees every tick."""
        with self._lock:
            item = self._sessions.get(session_id)
            if item is None:
                return None
            state = item[0].state
            legs = {}
            for position in state["open"]:
                for number, leg in enumerate(position["legs"]):
                    if "exit" not in leg:
                        pnl = (1 if leg["action"] == "BUY" else -1) * (leg["last"] - leg["entry"]) * leg["qty"]
                        legs[f"{position['id']}-{number}"] = [round(leg["last"], 2), round(pnl, 2)]
            session = item[0]
            params = {"kind": getattr(session, "kind", "strategy"), "strategy": session.strategy, "symbols": session.symbols}
            return {"net_pnl": net_pnl(state), "legs": legs, "shape": state_shape(state), "status": self._status.get(session_id, ("waiting", ""))[0],
                    **session_margin(params, state)}


def margin_status(strategy: dict, symbols: List[str], state: Dict[str, Any]) -> Dict[str, Optional[float]]:
    """Margin allocated for today, margin blocked by open positions now, and the share used."""
    allocated = float(state.get("capital_today") or 0.0)
    try:
        spec = with_symbols(parse_strategy(strategy), symbols)
    except SpecError:
        return {"margin_allocated": allocated or None, "margin_used": None, "margin_utilisation": None}
    if spec.capital is not None:
        allocated = float(spec.capital)
    elif allocated <= 0 and state["open"]:
        # No new entries are allowed today (for example the position is already open), so size the
        # allocation from the instruments that are holding positions.
        held = {}
        for position in state["open"]:
            held.setdefault(position["symbol"], position["expiry"])
        share = 1.0 / len(held) if spec.multi_symbol == "portfolio" else 1.0
        allocated = sum(day_capital(spec, symbol, expiry, share) for symbol, expiry in held.items())
    used, basis = 0.0, "strategy"
    for position in state["open"]:
        legs = [l for l in position["legs"] if "exit" not in l]
        if not legs:
            continue
        value = position_margin(spec, position["symbol"], position["expiry"], int(position.get("structure", 0)), [l["qty"] for l in legs], position["legs"][0]["qty"])
        if value is None:
            basis = "estimated"
            value = estimate_margin(position["symbol"], [{"action": l["action"], "type": l["type"], "strike": l["strike"], "qty": l["qty"], "price": l.get("last", l["entry"])} for l in legs],
                                    state.get("spot", {}).get(position["symbol"]), state.get("day") == position["expiry"])
        used += value
    if not state["open"] and not any(item.has_margin for item in spec.symbols):
        basis = "estimated"
    utilisation = round(100.0 * used / allocated, 2) if allocated > 0 else None
    return {"margin_allocated": round(allocated, 2) if allocated else None, "margin_used": round(used, 2), "margin_utilisation": utilisation, "margin_basis": basis}


def net_pnl(state: Dict[str, Any]) -> float:
    realized = sum(t["net_pnl"] for t in state["closed"])
    unrealized = sum((1 if l["action"] == "BUY" else -1) * (l["last"] - l["entry"]) * l["qty"] - l.get("entry_cost", 0.0) for p in state["open"] for l in p["legs"] if "exit" not in l)
    realized_legs = sum(l["pnl"] - l["exit_cost"] - l["entry_cost"] for p in state["open"] for l in p["legs"] if "exit" in l)
    return round(realized + realized_legs + unrealized, 2)


def state_shape(state: Dict[str, Any]) -> str:
    """Changes whenever a position opens, closes or waits to fill, so the page knows to redraw."""
    legs_out = sum(1 for p in state["open"] for l in p["legs"] if "exit" in l)
    return f"{len(state['open'])}-{len(state['closed'])}-{len(state['pending'])}-{legs_out}"


def _public(row: sqlite3.Row, full: bool, live: Optional[Tuple[str, str]] = None) -> Dict[str, Any]:
    state = json.loads(row["state_json"])
    params = json.loads(row["params_json"])
    status, message = live or (row["status"], row["message"])
    source = str(params.get("strategy_id") or "")
    tags = (params["strategy"].get("strategy") or params["strategy"]).get("tags") or []
    name = (params["strategy"].get("strategy") or params["strategy"]).get("name") or row["name"]
    out = {"id": row["id"], "name": row["name"], "strategy": name, "strategy_file": source.split(":", 1)[-1] if source else None, "manual": "manual" in tags,
           "broker": row["broker"], "status": status, "message": message,
           "created_at": row["created_at"], "updated_at": row["updated_at"], "symbols": params["symbols"], "open_positions": len(state["open"]),
           "closed_trades": len(state["closed"]), "net_pnl": net_pnl(state), "shape": state_shape(state), "mode": "paper",
           "kind": params.get("kind", "strategy"), **session_margin(params, state)}
    if full:
        out.update(open=state["open"], closed=state["closed"][-200:][::-1], events=state["events"][-100:][::-1], daily=state["daily"], pending=len(state["pending"]),
                   pending_legs=[l for item in state["pending"] for l in item["legs"]])
    return out


def list_sessions(manager: Optional[ForwardManager] = None) -> List[Dict[str, Any]]:
    with _db() as con:
        return [_public(r, False, manager.live_status(r["id"]) if manager else None) for r in con.execute("SELECT * FROM forward_sessions ORDER BY id DESC").fetchall()]


def get_session(session_id: int, manager: Optional[ForwardManager] = None) -> Optional[Dict[str, Any]]:
    with _db() as con:
        row = con.execute("SELECT * FROM forward_sessions WHERE id=?", (session_id,)).fetchone()
    return _public(row, True, manager.live_status(session_id) if manager else None) if row else None


def session_report(session_id: int) -> Optional[Tuple[str, bytes]]:
    """Excel tradebook for a forward test: closed and open trades, daily P&L, charts and settings."""
    import pandas as pd

    from .report import build_report

    with _db() as con:
        row = con.execute("SELECT * FROM forward_sessions WHERE id=?", (session_id,)).fetchone()
    if row is None:
        return None
    state, params = json.loads(row["state_json"]), json.loads(row["params_json"])
    strategy = params["strategy"]
    name = strategy.get("name") or row["name"]
    trades, legs, open_rows = [], [], []
    for trade in state["closed"]:
        trades.append({"trade": trade["id"], "symbol": trade["symbol"], "date": trade["date"], "expiry": trade["expiry"], "signal": trade["signal"],
                       "entry_time": trade["fill_ts"].replace("T", " "), "exit_time": trade["exit_ts"].replace("T", " "),
                       "legs": " | ".join(f"{l['action'][0]} {l.get('label') or format(l['strike'], 'g') + l['type']}" for l in trade["legs"]), "exit_reason": trade["exit_reason"],
                       "gross_pnl": trade["gross_pnl"], "costs": trade["costs"], "net_pnl": trade["net_pnl"]})
    for status, group in (("Closed", state["closed"]), ("Open", state["open"])):
        for trade in group:
            for leg in trade["legs"]:
                closed = "exit" in leg
                legs.append({"trade": trade["id"], "status": "Closed" if closed else "Open", "symbol": trade["symbol"], "expiry": trade["expiry"],
                             "action": leg["action"], "type": leg["type"], "strike": leg["strike"], "qty": leg["qty"],
                             "entry_time": str(leg.get("entry_ts", trade.get("fill_ts", ""))).replace("T", " "), "entry_price": leg["entry"],
                             "exit_time": str(leg.get("exit_ts", "")).replace("T", " "), "exit_price": leg.get("exit"), "ltp": None if closed else leg["last"],
                             "reason": leg.get("reason", "open"), "pnl": round(leg["pnl"] if closed else (1 if leg["action"] == "BUY" else -1) * (leg["last"] - leg["entry"]) * leg["qty"], 2),
                             "costs": round(leg.get("entry_cost", 0.0) + leg.get("exit_cost", 0.0), 2)})
                if status == "Open" and not closed:
                    open_rows.append({"trade": trade["id"], "symbol": trade["symbol"], "leg": f"{leg['action']} {leg.get('label') or format(leg['strike'], 'g') + leg['type']}", "qty": leg["qty"],
                                      "entry_price": leg["entry"], "ltp": leg["last"], "pnl": legs[-1]["pnl"]})
    capital = strategy.get("capital") or state.get("capital_today") or 0.0
    daily = pd.DataFrame([{"date": day, "pnl": pnl, "capital": capital, "limit_hit": False} for day, pnl in sorted(state["daily"].items())],
                         columns=["date", "pnl", "capital", "limit_hit"])
    trade_frame = pd.DataFrame(trades, columns=["trade", "symbol", "date", "expiry", "signal", "entry_time", "exit_time", "legs", "exit_reason", "gross_pnl", "costs", "net_pnl"])
    status = row["status"]
    margin = session_margin(params, state)
    shown = lambda value, suffix="": "Not set in the strategy" if value is None else f"{value:,.2f}{suffix}"
    info = [("Strategy", name), ("Instruments", ", ".join(params["symbols"])), ("Live prices", row["broker"].capitalize()), ("Status", status.capitalize()),
            ("Margin allocated today (Rs)", shown(margin["margin_allocated"])), ("Margin used now (Rs)", shown(margin["margin_used"])),
            ("Margin utilisation now", shown(margin["margin_utilisation"], " %")),
            ("Margin basis", "Estimated from open legs (the strategy sets no margin)" if margin.get("margin_basis") == "estimated" else "Strategy margin settings"),
            ("Started", row["created_at"].replace("T", " ")), ("Last update", row["updated_at"].replace("T", " ")),
            ("Open trades", len(state["open"])), ("Closed trades", len(state["closed"])), ("Net P&L now (Rs)", net_pnl(state)), ("Fills", "Simulated paper trades. No orders were sent.")]
    content = build_report(name, "Forward test report", info, strategy, daily, trade_frame, pd.DataFrame(legs), strategy.get("risk_free_pct", 6.0),
                           extra_sheets={"Open positions": pd.DataFrame(open_rows, columns=["trade", "symbol", "leg", "qty", "entry_price", "ltp", "pnl"])})
    return name, content

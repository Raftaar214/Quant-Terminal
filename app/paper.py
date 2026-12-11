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
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from . import algos, black76, legs, secure_store
from .brokers import AuthError, Broker, BrokerError, create_broker
from .brokers.base import Instruments
from .config import expiry_close, instruments, last_bar, load_settings, lot_size, runtime_dir
from .costs import order_cost, slipped, validate_rates
from .deciders import Bar, DayInfo, Enter, ExitAll, build_decider
from .engine import FRESH_MINUTES, day_capital, estimate_margin, parity_forward, position_margin
from .selectors import ChainView, select_strikes
from .strategy_spec import SpecError, StrategySpec, StrikeRule, describe, from_minutes, parse_strategy, to_minutes, with_symbols

IST = timezone(timedelta(hours=5, minutes=30))
MAX_EVENTS = 300
SAVE_SECONDS = 1.0
FEED_SILENT_SECONDS = 20.0
QUOTE_FRESH_SECONDS = 30.0


def now_ist() -> datetime:
    return datetime.now(IST).replace(tzinfo=None)


def trade_time(extra: Optional[dict]) -> Optional[datetime]:
    """The exchange time of a tick's last trade (IST, like the app's clock), or None when the feed did not send one."""
    stamp = (extra or {}).get("ltt")
    if not isinstance(stamp, (int, float)) or stamp < 10 ** 12:
        return None
    return datetime.fromtimestamp(stamp / 1000.0, IST).replace(tzinfo=None)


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

    def log_no_entry_day(self, moment: datetime, symbol: str, expiry: str, day: str) -> None:
        """Say once a day why an instrument takes no entries, so an idle test does not look stuck."""
        spec = self.spec
        if spec.calendar_days_before_expiry is not None or not spec.entry_dte or any(
                e["kind"] == "idle" and e["ts"][:10] == day and e["text"].startswith(f"{symbol}:") for e in self.state["events"]):
            return
        away = business_days_between(day, expiry)
        allowed = ", ".join(str(d) for d in sorted(spec.entry_dte))
        self.log(moment, "idle", f"{symbol}: no entries today. Expiry {expiry} is {away} trading days away; the strategy enters {allowed} trading days before expiry.")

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
            elif not self.spec.dynamic:
                self.log_no_entry_day(moment, symbol, expiry, day)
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

    def catch_up(self, broker: Broker, clock: Callable[[], datetime], pause: float = 0.13) -> List[str]:
        """Start today from the market open: replay today's one-minute candles of every contract through the same
        paper rules, so entries, stops and exits missed before the test started are filled. Inside a minute the price
        goes open, then the nearer of high and low, then the other, then close. Returns the keys to stream live."""
        day = clock().date()
        opens = [to_minutes(instruments()[s]["session_open"]) for s in self.symbols]
        first = min(opens) if opens else 9 * 60 + 15
        start = datetime.combine(day, datetime.min.time()).replace(hour=first // 60, minute=first % 60, tzinfo=clock().tzinfo)
        keys = self.prepare_day(start, broker)
        candles: Dict[str, List[dict]] = {}
        missing = 0
        for key in keys:
            try:
                candles[key] = broker.intraday_candles(key, day.isoformat())
            except AuthError:
                raise
            except BrokerError:
                missing += 1
            if pause:
                time.sleep(pause)
        now = clock()
        current = _minute(now)
        ticks = []
        for key, rows in candles.items():
            for bar in rows:
                at_ = datetime.combine(day, datetime.strptime(bar["t"], "%H:%M").time()).replace(tzinfo=now.tzinfo)
                if at_ >= current:
                    continue                         # the minute still forming is finished by live ticks
                middle = (bar["l"], bar["h"]) if bar["c"] >= bar["o"] else (bar["h"], bar["l"])
                for second, price in zip((1, 20, 40, 59), (bar["o"], *middle, bar["c"])):
                    ticks.append((at_ + timedelta(seconds=second), key, float(price)))
        ticks.sort(key=lambda t: t[0])
        for moment, key, price in ticks:
            self.on_tick(moment, key, price)
        self.advance(current)
        entries = sum(1 for p in self.state["open"] + self.state["closed"] if p.get("date") == day.isoformat())
        last = _hhmm(current - timedelta(minutes=1))
        note = f" {missing} contracts had no candles." if missing else ""
        self.log(now, "catch_up", f"Caught up {_hhmm(start)} to {last} from today's one-minute candles: {entries} entries filled. "
                                  f"Inside each minute the price runs open, high/low, close, so fills in that period are close to, not exactly, the live ones.{note}")
        return keys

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

    def _close_leg(self, moment: datetime, leg: dict, price: float, reason: str, settled: bool = False, exact: bool = False) -> None:
        spec = self.spec
        is_buy = leg["action"] == "BUY"
        fill = float(price) if settled or exact else float(slipped(price, not is_buy, spec.slippage_pct, spec.slippage_min_points))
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

    def square_off_leg(self, moment: datetime, position: dict, number: int, price: Optional[float]) -> float:
        """Close one leg by hand: at the given bid (a bought leg) or ask (a sold leg), else at its last price with the usual slippage.
        The rest of the position stays open and keeps its own exits."""
        leg = position["legs"][number]
        self._close_leg(moment, leg, price if price else leg["last"], "manual_square_off", exact=bool(price))
        self.log(moment, "square_off", leg_square_off_text(leg, bool(price)))
        self._archive(moment)
        return leg["exit"]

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


def leg_square_off_text(leg: dict, at_quote: bool) -> str:
    """The activity line for a leg closed by hand."""
    side = "SELL" if leg["action"] == "BUY" else "BUY"
    where = ("bid" if leg["action"] == "BUY" else "ask") if at_quote else "last price"
    name = leg.get("label") or (f"{float(leg['strike']):g} {leg.get('type', '')}".strip() if leg.get("strike") is not None else leg.get("type", "leg"))
    net = leg["pnl"] - leg.get("entry_cost", 0.0) - leg.get("exit_cost", 0.0)
    return f"Squared off by hand: {side} {name} @ {leg['exit']:.2f} ({where}), leg net {net:,.2f}"


# persistence and runner
def build_session(params: Dict[str, Any], state: Optional[dict] = None):
    """A strategy session, or a manual leg trade picked from the instrument file."""
    if params.get("kind") == "legs":
        return legs.LegSession(params["strategy"], params["cost_rates"], state)
    if params.get("kind") == "algo":
        return algos.AlgoSession(params["strategy"], params["cost_rates"], state)
    return PaperSession(params["strategy"], params["symbols"], params["cost_rates"], state)


def session_margin(params: Dict[str, Any], state: Dict[str, Any]) -> Dict[str, Optional[float]]:
    if params.get("kind") == "legs":
        return legs.margin_status(params["strategy"], state)
    if params.get("kind") == "algo":
        return algos.margin_status(params["strategy"], state)
    return margin_status(params["strategy"], params["symbols"], state)


def _db() -> sqlite3.Connection:
    con = sqlite3.connect(runtime_dir() / "app.db", timeout=30)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA journal_mode=WAL")          # a reader of the database never holds up the runner's saves
    except sqlite3.OperationalError:
        pass                                            # only the first switch can meet a busy database; the next connection tries again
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
        self._ticks: "queue.Queue[Tuple[str, str, float, datetime, Optional[datetime]]]" = queue.Queue()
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
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)          # the runner finishes its last pass before the final save, so nothing writes after it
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
            try:
                self.pump(block=0.25)
            except Exception:                  # the runner thread serves every test: one fault must never end it
                traceback.print_exc()
                self._stop.wait(1.0)

    def _load_sessions(self) -> None:
        with self._lock, _db() as con:
            for row in con.execute("SELECT * FROM forward_sessions WHERE status IN ('running','waiting')").fetchall():
                try:
                    params = json.loads(row["params_json"])
                    session = self._attach(build_session(params, json.loads(row["state_json"])), row["broker"])
                except Exception as exc:       # one unreadable test must not keep the others from starting
                    con.execute("UPDATE forward_sessions SET status='error', message=? WHERE id=?",
                                (f"This test could not be loaded: {type(exc).__name__}: {exc}", row["id"]))
                    continue
                self._sessions[row["id"]] = (session, row["broker"])
                self._status[row["id"]] = ("waiting", "")

    def _attach(self, session, broker: str):
        """Algo sessions read the latest streamed values (bid, ask, quantities, volume, OI) of any instrument."""
        if hasattr(session, "book"):
            session.book = lambda key, _name=broker: self._quotes.get((_name, key), {})
        return session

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
                    if len(tick) >= 5 and tick[4]:
                        entry.update(tick[4])          # volume, open interest, best bid and ask quantity
                    traded = trade_time(tick[4]) if len(tick) >= 5 else None
                    self._ticks.put((name, key, price, stamp, traded))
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
        self._saved_at[session_id] = time.monotonic()
        try:
            _save(session_id, session, status, message)
        except sqlite3.Error as exc:           # busy or full disk: the test keeps running and is saved again on the next pass
            session.dirty = True
            print(f"Test {session_id} could not be saved and will be retried: {exc}", file=sys.stderr)

    def _fail(self, session_id: int, session: PaperSession, moment: datetime, exc: Exception) -> None:
        text = str(exc) if isinstance(exc, BrokerError) and str(exc) else f"{type(exc).__name__}: {exc}".rstrip(": ")
        traceback.print_exception(exc)
        session.log(moment, "error", text)
        self._status[session_id] = ("error", text)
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
                name, key, price, stamp, traded = item
                for session_id, (session, broker) in list(self._sessions.items()):
                    if broker == name:
                        try:
                            if getattr(session, "takes_trade_time", False):
                                session.on_tick(stamp, key, price, traded)    # candles by the exchange's trade time
                            else:
                                session.on_tick(stamp, key, price)
                        except MemoryError:            # passes by itself, and stopping here would leave an open position unwatched
                            print(f"Test {session_id}: low memory, this tick was skipped", file=sys.stderr)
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
                    if getattr(session, "resubscribe", None) is not None:
                        # an algo follows the at-the-money strike: stream the new window, drop the strikes it left
                        self.claim(broker, f"session:{session_id}", session.resubscribe)
                        session.resubscribe = None
                    silent = time.monotonic() - self._last_tick.get(broker, time.monotonic())
                    feed = self._feed_status.get(broker, "connecting")
                    message = "" if silent < FEED_SILENT_SECONDS and feed == "connected" else f"Live ticks are not arriving ({feed}). Paper fills wait for the next tick."
                    self._status[session_id] = ("running", message)
        except AuthError as exc:
            self.forget_broker(broker)
            self._fail(session_id, session, moment, exc)
            return
        except (BrokerError, OSError, MemoryError) as exc:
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

    def create(self, name: str, broker: str, strategy: dict, symbols: List[str], rates: dict, strategy_id: Optional[str] = None, kind: str = "strategy",
               catch_up: bool = False) -> int:
        params = {"strategy": strategy, "symbols": symbols, "cost_rates": rates, "strategy_id": strategy_id, "kind": kind}
        session = self._attach(build_session(params), broker)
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
        streamed = None
        if catch_up and kind == "strategy" and self._market_open(moment):
            streamed = session.catch_up(client, self.clock)
        with self._lock, _db() as con:
            session_id = con.execute("INSERT INTO forward_sessions (name, broker, status, created_at, updated_at, params_json, state_json) VALUES (?, ?, 'waiting', ?, ?, ?, ?)",
                                     (name, broker, stamp, stamp, json.dumps(params), json.dumps(session.state))).lastrowid
            self._sessions[session_id] = (session, broker)
            self._status[session_id] = ("waiting", "")
        if streamed is not None:
            self.claim(broker, f"session:{session_id}", streamed)
            self._status[session_id] = ("running", "")
            session.log(self.clock(), "feed", f"Subscribed to {len(streamed)} live instruments")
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

    def halt_session(self, session_id: int) -> bool:
        """Kill switch of an algo test: close its position at the bid and take no more entries today."""
        with self._lock:
            item = self._sessions.get(session_id)
            if item is None or not hasattr(item[0], "halt"):
                return False
            session = item[0]
            session.halt(self.clock())
            self._persist(session_id, session)
            return True

    def square_off_session(self, session_id: int) -> bool:
        """Close a running algo test's position at the bid; the test keeps running for its next trade."""
        with self._lock:
            item = self._sessions.get(session_id)
            if item is None or not hasattr(item[0], "square_off"):
                return False
            done = item[0].square_off(self.clock())
            self._persist(session_id, item[0])
            return done

    def square_off_leg(self, session_id: int, leg_id: str) -> Dict[str, Any]:
        """Close one open leg of a running test (any kind) at its streamed bid or ask. Raises KeyError when the test is not
        running and LookupError when the leg is not open."""
        with self._lock:
            item = self._sessions.get(session_id)
            if item is None:
                raise KeyError(session_id)
            session, name = item
            position_id, _, number = leg_id.partition("-")
            position = next((p for p in session.state["open"] if str(p["id"]) == position_id), None)
            if position is None or not number.isdigit() or int(number) >= len(position["legs"]) or "exit" in position["legs"][int(number)]:
                raise LookupError(leg_id)
            leg = position["legs"][int(number)]
            key = self._open_leg_keys(session).get(leg_id)
            quote = self._quotes.get((name, key), {}) if key else {}
            price = quote.get("bid") if leg["action"] == "BUY" else quote.get("ask")
            price = float(price) if isinstance(price, (int, float)) and price > 0 else None
            fill = session.square_off_leg(self.clock(), position, int(number), price)
            self._persist(session_id, session)
            self._bump()
            return {"leg": leg_id, "exit": fill, "at": ("bid" if leg["action"] == "BUY" else "ask") if price else "ltp"}

    def set_leg_levels(self, session_id: int, leg_id: str, stop: Optional[float], target: Optional[float]) -> Dict[str, Any]:
        """Set or clear the typed stop and target of one open leg of a running manual leg trade. Raises KeyError when the
        test is not running, LookupError when the leg is not open and ValueError when a level is refused or the test is a
        strategy or algo test, whose exits come from their own rules."""
        with self._lock:
            item = self._sessions.get(session_id)
            if item is None:
                raise KeyError(session_id)
            session = item[0]
            if getattr(session, "kind", None) != "legs":
                raise ValueError("A stop and target by hand are for manual leg trades only; strategy and algo tests exit by their own rules")
            position_id, _, number = leg_id.partition("-")
            position = next((p for p in session.state["open"] if str(p["id"]) == position_id), None)
            if position is None or not number.isdigit():
                raise LookupError(leg_id)
            leg = session.set_leg_levels(self.clock(), position, int(number), stop, target)
            self._persist(session_id, session)
            self._bump()
            return {"leg": leg_id, "stop": leg.get("user_stop"), "target": leg.get("user_target")}

    def update_algo_params(self, session_id: int, changes: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Change exit and risk settings of a running algo test and save them, so a restart keeps them."""
        with self._lock:
            item = self._sessions.get(session_id)
            if item is None or not hasattr(item[0], "update_params"):
                return None
            session = item[0]
            params = session.update_params(changes, self.clock())
            with _db() as con:
                row = con.execute("SELECT params_json FROM forward_sessions WHERE id=?", (session_id,)).fetchone()
                stored = json.loads(row["params_json"])
                stored["strategy"]["params"] = params
                con.execute("UPDATE forward_sessions SET params_json=? WHERE id=?", (json.dumps(stored), session_id))
            self._persist(session_id, session)
            return params

    def algo_live(self, session_id: int) -> Optional[Dict[str, Any]]:
        """The option chain a running algo test watches, priced from the live feed."""
        with self._lock:
            item = self._sessions.get(session_id)
            if item is None or not hasattr(item[0], "live_chain"):
                return None
            return item[0].live_chain(self.clock())

    def memory_state(self, session_id: int) -> Optional[dict]:
        """A copy of a running test's state as it is now, newer than the last save to the database."""
        with self._lock:
            item = self._sessions.get(session_id)
            return json.loads(json.dumps(item[0].state)) if item is not None else None

    def live_status(self, session_id: int) -> Optional[Tuple[str, str]]:
        return self._status.get(session_id) if session_id in self._sessions else None

    def _open_leg_keys(self, session) -> Dict[str, str]:
        """Live instrument key of every open leg, by the leg id the page uses (position id - leg number)."""
        out: Dict[str, str] = {}
        for position in session.state["open"]:
            market = None if getattr(session, "kind", "") in ("legs", "algo") else session.markets.get((position["symbol"], position["expiry"]))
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
            out = {"net_pnl": net_pnl(state), **pnl_parts(state), "legs": legs, "shape": state_shape(state), "status": self._status.get(session_id, ("waiting", ""))[0],
                   **session_margin(params, state)}
            if hasattr(session, "live_chain"):
                # an algo page redraws its option chain and status with every tick; a new signal, scan or phase redraws the page
                out["chain"] = session.live_chain(self.clock())
                out["algo_live"] = algos.live_status(session.plan, state)
                out["shape"] += "|" + algos.live_shape(state)
            return out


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


def pnl_parts(state: Dict[str, Any]) -> Dict[str, float]:
    """Realised: closed trades and legs already exited, net of costs. Unrealised: open legs at their last price, less their entry cost."""
    realized = sum(t["net_pnl"] for t in state["closed"])
    realized += sum(l["pnl"] - l["exit_cost"] - l["entry_cost"] for p in state["open"] for l in p["legs"] if "exit" in l)
    unrealized = sum((1 if l["action"] == "BUY" else -1) * (l["last"] - l["entry"]) * l["qty"] - l.get("entry_cost", 0.0) for p in state["open"] for l in p["legs"] if "exit" not in l)
    return {"realised_pnl": round(realized, 2), "unrealised_pnl": round(unrealized, 2)}


def net_pnl(state: Dict[str, Any]) -> float:
    parts = pnl_parts(state)
    return round(parts["realised_pnl"] + parts["unrealised_pnl"], 2)


def delta_window(rule: StrikeRule) -> Optional[Tuple[float, float]]:
    """The deltas a delta-rule leg may be entered at: target +/- tolerance, as in the backtester."""
    if rule.rule != "delta" or rule.delta is None:
        return None
    tolerance = float("inf") if rule.tolerance is None else rule.tolerance
    return max(rule.delta - tolerance, 0.0), rule.delta + tolerance


def delta_checks(spec: StrategySpec, state: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Each delta-rule leg's entry delta against its rule, keyed "<position id>-<leg number>". Read only: positions are never changed."""
    out: Dict[str, Dict[str, Any]] = {}
    for position in list(state["open"]) + list(state["closed"]):
        number = int(position.get("structure", 0))
        if number >= len(spec.groups):
            continue
        rules = spec.groups[number].legs
        for i, leg in enumerate(position["legs"]):
            window = delta_window(rules[i].strike) if i < len(rules) else None
            if window is None or leg.get("entry_delta") is None or not np.isfinite(leg["entry_delta"]):
                continue
            delta = round(abs(leg["entry_delta"]) * 100.0, 1)
            high = "up" if not np.isfinite(window[1]) else f"{window[1]:g}"
            out[f"{position['id']}-{i}"] = {"delta": delta, "rule": f"{window[0]:g} to {high}", "ok": bool(window[0] - 1e-6 <= abs(leg["entry_delta"]) * 100.0 <= window[1] + 1e-6)}
    return out


def state_shape(state: Dict[str, Any]) -> str:
    """Changes whenever a position opens, closes or waits to fill, so the page knows to redraw."""
    legs_out = sum(1 for p in state["open"] for l in p["legs"] if "exit" in l)
    return f"{len(state['open'])}-{len(state['closed'])}-{len(state['pending'])}-{legs_out}"


def _public(row: sqlite3.Row, full: bool, live: Optional[Tuple[str, str]] = None, state: Optional[dict] = None) -> Dict[str, Any]:
    state = state if state is not None else json.loads(row["state_json"])
    params = json.loads(row["params_json"])
    status, message = live or (row["status"], row["message"])
    source = str(params.get("strategy_id") or "")
    tags = (params["strategy"].get("strategy") or params["strategy"]).get("tags") or []
    name = (params["strategy"].get("strategy") or params["strategy"]).get("name") or row["name"]
    out = {"id": row["id"], "name": row["name"], "strategy": name, "strategy_file": source.split(":", 1)[-1] if source else None, "manual": "manual" in tags,
           "broker": row["broker"], "status": status, "message": message,
           "created_at": row["created_at"], "updated_at": row["updated_at"], "symbols": params["symbols"], "open_positions": len(state["open"]),
           "closed_trades": len(state["closed"]), "net_pnl": net_pnl(state), **pnl_parts(state), "shape": state_shape(state), "mode": "paper",
           "kind": params.get("kind", "strategy"), **session_margin(params, state)}
    if params.get("kind") == "algo":
        out["algo_name"] = algos.ALGOS[params["strategy"]["algo"]]["label"]
        out["shape"] += "|" + algos.live_shape(state)
    if full and params.get("kind") == "algo":
        out["algo"] = algos.view(params["strategy"], state)
    if full and params.get("kind", "strategy") == "strategy":
        try:
            spec = with_symbols(parse_strategy(params["strategy"]), params["symbols"])
            out["rules"] = [list(r) for r in describe(spec)]
            out["delta_checks"] = {} if spec.dynamic else delta_checks(spec, state)
        except (SpecError, KeyError, TypeError, ValueError):
            out["rules"], out["delta_checks"] = [], {}
    if full:
        # newest first by the time each event happened: replayed earlier candles log their own minute after the start line
        events = sorted(state["events"], key=lambda e: e["ts"])[-100:][::-1]
        out.update(open=state["open"], closed=state["closed"][-200:][::-1], events=events, daily=state["daily"], pending=len(state["pending"]),
                   pending_legs=[l for item in state["pending"] for l in item["legs"]])
    return out


def list_sessions(manager: Optional[ForwardManager] = None) -> List[Dict[str, Any]]:
    with _db() as con:
        return [_public(r, False, manager.live_status(r["id"]) if manager else None) for r in con.execute("SELECT * FROM forward_sessions ORDER BY id DESC").fetchall()]


def get_session(session_id: int, manager: Optional[ForwardManager] = None) -> Optional[Dict[str, Any]]:
    with _db() as con:
        row = con.execute("SELECT * FROM forward_sessions WHERE id=?", (session_id,)).fetchone()
    if row is None:
        return None
    return _public(row, True, manager.live_status(session_id) if manager else None, manager.memory_state(session_id) if manager else None)


def margin_peaks(params: Dict[str, Any], state: Dict[str, Any]) -> Dict[str, float]:
    """Highest margin blocked at any moment of each day, worked out again from when every leg was entered and exited.
    Days on which the margin cannot be worked out (a strategy with only a fixed capital) are left out."""
    positions = list(state["open"]) + list(state["closed"])
    start = lambda leg, position: str(leg.get("entry_ts") or position.get("fill_ts") or "")[:19]
    moments = sorted({t for p in positions for l in p["legs"] for t in (start(l, p), str(l.get("exit_ts") or "")[:19]) if t})
    peaks: Dict[str, float] = {}
    for moment in moments:
        held = []
        for position in positions:
            legs = []
            for leg in position["legs"]:
                begun = start(leg, position)
                if not begun or begun > moment:
                    continue
                copy = dict(leg)
                if not (leg.get("exit_ts") and str(leg["exit_ts"])[:19] <= moment):
                    copy.pop("exit", None)          # still open at this moment
                legs.append(copy)
            if any("exit" not in l for l in legs):
                held.append({**position, "legs": legs})
        try:
            used = session_margin(params, {**state, "open": held, "day": moment[:10]}).get("margin_used")
        except (KeyError, TypeError, ValueError, SpecError):
            used = None
        if used is not None:
            peaks[moment[:10]] = max(peaks.get(moment[:10], 0.0), float(used))
    return peaks


def _report_frames(state: Dict[str, Any]):
    """Closed trades, every leg (closed and open) and the open positions of a forward test, laid out like a backtest's."""
    import pandas as pd

    from .report_data import LEG_COLUMNS, TRADE_COLUMNS

    def stamp(day: str, value: Any) -> str:
        text = str(value or "")
        return f"{day} {text}" if len(text) == 5 and ":" in text else text.replace("T", " ")[:16]

    trades, legs, open_rows = [], [], []
    for trade in state["closed"]:
        credit = sum((1 if l["action"] == "SELL" else -1) * l["entry"] * l["qty"] for l in trade["legs"])
        trades.append({"entry_id": trade["id"], "symbol": trade["symbol"], "date": trade["date"], "expiry": trade["expiry"], "structure": trade.get("structure"),
                       "signal_ts": stamp(trade["date"], trade.get("signal")), "fill_ts": stamp(trade["date"], trade.get("fill_ts")),
                       "exit_ts": stamp(trade["date"], trade.get("exit_ts")), "legs": "", "net_credit": round(credit, 2), "exit_reason": trade["exit_reason"],
                       "gross_pnl": trade["gross_pnl"], "costs": trade["costs"], "net_pnl": trade["net_pnl"], "flags": ""})
    for group, is_open in ((state["closed"], False), (state["open"], True)):
        for trade in group:
            for leg in trade["legs"]:
                closed = "exit" in leg
                pnl = leg["pnl"] if closed else (1 if leg["action"] == "BUY" else -1) * (leg["last"] - leg["entry"]) * leg["qty"]
                legs.append({"entry_id": trade["id"], "symbol": trade["symbol"], "expiry": trade.get("expiry") or leg.get("expiry"), "type": leg["type"],
                             "strike": leg.get("strike"), "action": leg["action"], "qty": leg["qty"], "entry_ts": str(leg.get("entry_ts", trade.get("fill_ts", ""))).replace("T", " "),
                             "entry_price": leg["entry"], "exit_ts": str(leg.get("exit_ts", "")).replace("T", " ") or None, "exit_price": leg.get("exit"),
                             "reason": leg.get("reason", "open"), "gross_pnl": round(pnl, 2), "costs": round(leg.get("entry_cost", 0.0) + leg.get("exit_cost", 0.0), 2),
                             "ltp": None if closed else leg["last"], "date": trade.get("date")})
                if is_open and not closed:
                    open_rows.append({"trade": trade["id"], "symbol": trade["symbol"], "expiry": trade.get("expiry") or leg.get("expiry"),
                                      "leg": f"{leg['action']} {leg.get('label') or format(leg['strike'], 'g') + leg['type']}", "qty": leg["qty"],
                                      "entry_price": leg["entry"], "ltp": leg["last"], "pnl": round(pnl, 2)})
    return (pd.DataFrame(trades, columns=TRADE_COLUMNS), pd.DataFrame(legs, columns=LEG_COLUMNS + ["ltp", "date"]),
            pd.DataFrame(open_rows, columns=["trade", "symbol", "expiry", "leg", "qty", "entry_price", "ltp", "pnl"]))


def session_report(session_id: int, fmt: str = "xlsx", manager: Optional["ForwardManager"] = None) -> Optional[Tuple[str, bytes]]:
    """Excel workbook or HTML page for a forward test: summary, charts, day-wise P&L, every trade and leg, open positions, settings."""
    import pandas as pd

    from .report import build_html_report, build_report

    with _db() as con:
        row = con.execute("SELECT * FROM forward_sessions WHERE id=?", (session_id,)).fetchone()
    if row is None:
        return None
    state = (manager.memory_state(session_id) if manager else None) or json.loads(row["state_json"])
    params = json.loads(row["params_json"])
    strategy = params["strategy"]
    name = strategy.get("name") or row["name"]
    trades, legs_frame, open_frame = _report_frames(state)
    margin = session_margin(params, state)
    capital = (strategy.get("params") or {}).get("capital") or strategy.get("capital") or margin.get("margin_allocated") or 0.0
    daily_pnl = dict(state["daily"])
    if state.get("day") and state["day"] >= max(daily_pnl, default=""):
        # the test's current day: realised so far plus the open legs at their last price
        daily_pnl[state["day"]] = round(state.get("realized_today", 0.0) + sum(
            (1 if l["action"] == "BUY" else -1) * (l["last"] - l["entry"]) * l["qty"] for p in state["open"] for l in p["legs"] if "exit" not in l), 2)
    peaks = margin_peaks(params, state)
    daily = pd.DataFrame([{"date": day, "pnl": pnl, "capital": float(capital or 0.0), "limit_hit": False,
                           "margin_peak": peaks.get(day, 0.0) if peaks else None} for day, pnl in sorted(daily_pnl.items())],
                         columns=["date", "pnl", "capital", "limit_hit", "margin_peak"])
    status = (manager.live_status(session_id) if manager else None) or (row["status"], row["message"])
    shown = lambda value, suffix="": "Not set in the strategy" if value is None else f"{value:,.2f}{suffix}"
    kind_label = {"algo": "Algo paper test", "legs": "Manual paper trade"}.get(params.get("kind"), "Strategy paper test")
    info = [("Test", f"#{session_id} · {row['name']}"), ("Type", kind_label), ("Instruments", ", ".join(params["symbols"])), ("Live prices", row["broker"].capitalize()),
            ("Status", status[0].capitalize()), ("Capital", shown(float(capital) if capital else None)),
            ("Margin used now", shown(margin["margin_used"])), ("Started", row["created_at"].replace("T", " ")), ("Last update", row["updated_at"].replace("T", " ")),
            ("Open trades", len(state["open"])), ("Closed trades", len(state["closed"])), ("Net P&L now", f"{net_pnl(state):,.2f}"),
            ("Fills", "Simulated paper trades. No orders were sent.")]
    builder = build_html_report if fmt == "html" else build_report
    content = builder(f"{name} · paper test #{session_id}", "Forward test report", info, strategy, daily, trades, legs_frame,
                      (strategy.get("risk_free_pct") or 6.0), extra_sheets={"Open positions": open_frame})
    return name, content

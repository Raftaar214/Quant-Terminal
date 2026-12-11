"""Manual paper trades built leg by leg from the Upstox instrument file.

A leg trade executes every leg together like a basket of market orders: a buy pays the best ask and a sell gets
the best bid. If any leg's market is closed or any leg has no bid or ask, no leg is executed from the quotes;
instead every leg fills at its first live tick once all their markets are open, so a hedged structure is never
left half built. Stops, targets and the exit time act only while the markets are trading. All legs exit together
on a rupee stop loss or target, at a set time, at expiry, or when you stop the trade.
Options left open at expiry settle at their intrinsic value from the underlying's last price.
No order is sent to the broker.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from . import leg_levels
from .config import instruments, last_bar
from .costs import order_cost, validate_rates
from .engine import estimate_margin
from .strategy_spec import SpecError

MAX_EVENTS = 300
MAX_LEGS = 8
COST_SEGMENT = {"CE": "options", "PE": "options", "FUT": "futures", "EQ": "equity_delivery"}
# Margin rates for underlyings that config/instruments.json does not list.
DEFAULT_RATES = {"INDEX": {"price_scan": 0.0915, "exposure_rate": 0.02, "expiry_day_exposure_rate": 0.02},
                 "EQUITY": {"price_scan": 0.15, "exposure_rate": 0.035, "expiry_day_exposure_rate": 0.0},
                 "COM": {"price_scan": 0.10, "exposure_rate": 0.01, "expiry_day_exposure_rate": 0.0},
                 "CUR": {"price_scan": 0.03, "exposure_rate": 0.01, "expiry_day_exposure_rate": 0.0}}


def _hhmm(moment: datetime) -> str:
    return moment.strftime("%H:%M")


def session_start(segment: str) -> str:
    """First minute of continuous trading. NSE and BSE cash and F&O start at 09:15 after the pre-open."""
    return "09:00" if segment in ("MCX_FO", "NSE_COM", "NCD_FO", "BCD_FO") else "09:15"


def session_end(segment: str, day: str) -> str:
    """Label of the last minute of a segment's continuous trading."""
    if segment in ("NSE_EQ", "BSE_EQ"):
        # From 3 Aug 2026 continuous equity trading ends at 15:15 and a closing auction sets the close
        return "15:14" if day >= "2026-08-03" else "15:29"
    if segment in ("MCX_FO", "NSE_COM"):
        return last_bar("CRUDEOIL", day)
    if segment in ("NCD_FO", "BCD_FO"):
        return "16:59"
    return last_bar("SENSEX" if segment.startswith("BSE") else "NIFTY", day)


def segment_open(segment: str, moment: datetime) -> bool:
    """True while the segment's regular session is trading."""
    if moment.weekday() >= 5:
        return False
    return session_start(segment) <= _hhmm(moment) <= session_end(segment, moment.date().isoformat())


def build_plan(name: str, picks: List[Dict[str, Any]], found: Dict[str, Dict[str, Any]], *, stop_loss: Optional[float] = None, target: Optional[float] = None,
               exit_time: Optional[str] = None, capital: Optional[float] = None, today: str, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Check the chosen legs against the instrument file and return the saved plan."""
    if not picks:
        raise SpecError("Add at least one leg")
    if len(picks) > MAX_LEGS:
        raise SpecError(f"A manual trade can have at most {MAX_LEGS} legs")
    legs = []
    for number, pick in enumerate(picks, 1):
        row = found.get(pick.get("key"))
        if row is None:
            raise SpecError(f"Leg {number}: instrument {pick.get('key')!r} is not in the instrument file. Refresh the file and pick it again.")
        if pick.get("action") not in ("BUY", "SELL"):
            raise SpecError(f"Leg {number}: action must be BUY or SELL")
        try:
            lots = float(pick.get("lots") or 0)
        except (TypeError, ValueError):
            lots = 0.0
        if not math.isfinite(lots) or lots <= 0 or lots != int(lots):
            raise SpecError(f"Leg {number}: lots must be a whole number greater than 0")
        if row["expiry"] and row["expiry"] < today:
            raise SpecError(f"Leg {number}: {row['symbol']} has expired")
        if now is not None and row["expiry"] == today and _hhmm(now) > session_end(row["segment"], today):
            raise SpecError(f"Leg {number}: {row['symbol']} expires today and its market has closed")
        legs.append({"key": row["key"], "label": row["symbol"], "segment": row["segment"], "type": row["type"], "underlying": row["underlying"],
                     "underlying_key": row["underlying_key"], "underlying_type": row["underlying_type"], "expiry": row["expiry"], "strike": float(row["strike"]),
                     "lot_size": float(row["units_per_lot"]), "units_per_lot": float(row["units_per_lot"]), "lots": int(lots), "action": pick["action"]})
    for value, what in ((stop_loss, "Stop loss"), (target, "Target"), (capital, "Capital")):
        if value is not None and (not math.isfinite(float(value)) or float(value) <= 0):
            raise SpecError(f"{what} must be greater than 0, or left blank")
    if exit_time:
        try:
            datetime.strptime(exit_time, "%H:%M")
        except ValueError:
            raise SpecError("Exit time must be HH:MM") from None
        for leg in legs:
            start, end = session_start(leg["segment"]), session_end(leg["segment"], today)
            if not start <= exit_time <= end:
                raise SpecError(f"Exit time {exit_time} is outside the trading hours of {leg['label']} ({start} to {end})")
    underlyings = sorted({leg["underlying"] for leg in legs})
    title = (name or "").strip() or " / ".join(f"{'B' if l['action'] == 'BUY' else 'S'} {l['label']}" for l in legs)[:80]
    return {"name": title, "tags": ["manual", "legs"], "legs": legs, "stop_loss": stop_loss, "target": target, "exit_time": exit_time or None,
            "capital": capital, "underlyings": underlyings}


class LegSession:
    """Works like a strategy paper session for the forward test runner, but trades fixed instruments."""

    kind = "legs"

    def __init__(self, plan: dict, rates: dict, state: Optional[dict] = None):
        self.strategy, self.plan = plan, plan
        self.symbols = plan.get("underlyings") or []
        self.rates = validate_rates(rates)
        self.markets: Dict[str, bool] = {}
        self.deciders: Dict[str, Any] = {}
        self.dirty = False
        self.state: Dict[str, Any] = state or {
            "next_id": 1, "day": None, "pending": [], "open": [], "closed": [], "events": [], "daily": {}, "realized_today": 0.0, "last_tick": None, "ticks": 0,
            "spot": {}, "closed_through": None, "finished": False}
        if state is None:
            self.state["pending"].append({"id": 1, "symbol": ", ".join(self.symbols), "expiry": min((l["expiry"] for l in plan["legs"] if l["expiry"]), default=""),
                                          "date": None, "signal": "manual", "structure": 0,
                                          "legs": [{"key": l["key"], "label": l["label"], "segment": l["segment"], "action": l["action"], "type": l["type"],
                                                    "strike": l["strike"], "expiry": l["expiry"], "underlying": l["underlying"], "lots": l["lots"],
                                                    "qty": l["lots"] * l["units_per_lot"]} for l in plan["legs"]]})
            self.state["next_id"] = 2

    @property
    def finished(self) -> bool:
        return bool(self.state.get("finished"))

    def log(self, moment: datetime, kind: str, text: str) -> None:
        self.state["events"].append({"ts": moment.isoformat(timespec="seconds"), "kind": kind, "text": text})
        del self.state["events"][:-MAX_EVENTS]
        self.dirty = True

    def prepare_day(self, moment: datetime, broker=None) -> List[str]:
        state, day = self.state, moment.date().isoformat()
        if state["day"] != day:
            if state["day"] is not None:
                state["daily"][state["day"]] = round(state["realized_today"] + self.unrealized(), 2)
            state.update(day=day, realized_today=0.0)
        self.markets = {"legs": True}
        keys = {l["key"] for l in self.plan["legs"]} | {l["underlying_key"] for l in self.plan["legs"] if l["underlying_key"]}
        self.dirty = True
        return sorted(keys)

    # entries
    def fill_from_quotes(self, moment: datetime, quotes: Dict[str, Dict[str, Optional[float]]]) -> None:
        """Execute at once like a market order: a buy pays the best ask and a sell gets the best bid.
        A leg whose market is closed, or that has no bid or ask, fills at its first live tick instead."""
        if self.state["day"] is None:
            self.state["day"] = moment.date().isoformat()
        stamp = moment.isoformat(timespec="seconds")
        for item in self.state["pending"]:
            closed = sorted({l["segment"] for l in item["legs"] if not segment_open(l["segment"], moment)})
            fills = {}
            for leg in item["legs"]:
                quote = quotes.get(leg["key"]) or {}
                price = quote.get("ask") if leg["action"] == "BUY" else quote.get("bid")
                if price and price > 0:
                    fills[leg["key"], leg["action"]] = (float(price), quote.get("ltp"))
            no_price = [l["label"] for l in item["legs"] if (l["key"], l["action"]) not in fills]
            if closed or no_price:
                reason = f"market closed for {', '.join(closed)}" if closed else f"no {'bid or ask'} for {', '.join(no_price)}"
                self.log(moment, "waiting", f"Not executed now ({reason}). Every leg fills at its first live price once all their markets are open.")
                continue
            for leg in item["legs"]:
                price, ltp = fills[leg["key"], leg["action"]]
                is_buy = leg["action"] == "BUY"
                leg.update(entry=price, last=float(ltp or price), entry_ts=stamp, filled_at="ask" if is_buy else "bid",
                           entry_cost=float(order_cost(price, leg["qty"], is_buy, COST_SEGMENT[leg["type"]], self.rates)))
        self._fill(moment)

    def _fill(self, moment: datetime) -> None:
        for item in list(self.state["pending"]):
            if all("entry" in leg for leg in item["legs"]):
                self.state["pending"].remove(item)
                stamp = moment.isoformat(timespec="seconds")
                position = {**item, "date": moment.date().isoformat(), "signal": _hhmm(moment), "fill_ts": stamp}
                exit_time = self.plan.get("exit_time")
                if exit_time:
                    at = datetime.fromisoformat(f"{moment.date().isoformat()}T{exit_time}:00")
                    position["exit_after"] = (at if at > moment else at + timedelta(days=1)).isoformat()
                self.state["open"].append(position)
                self.state["realized_today"] -= sum(leg["entry_cost"] for leg in item["legs"])
                self.log(moment, "entry", "Paper entry: " + ", ".join(f"{l['action']} {l['lots']:g} lot {l['label']} @ {l['entry']:.2f}" for l in item["legs"]))

    # ticks
    def on_tick(self, moment: datetime, key: str, price: float) -> None:
        if self.finished or not price > 0:
            return
        hit = False
        for leg in self.plan["legs"]:
            if leg["underlying_key"] == key:
                self.state["spot"][leg["underlying"]] = price
                hit = True
        stamp = moment.isoformat(timespec="seconds")
        for item in self.state["pending"]:
            if not all(segment_open(l["segment"], moment) for l in item["legs"]):
                continue                 # wait until every leg's market is trading, then fill each at its first tick
            for leg in item["legs"]:
                if leg["key"] == key and "entry" not in leg:
                    is_buy = leg["action"] == "BUY"
                    leg.update(entry=price, last=price, entry_ts=stamp, filled_at="ltp", entry_cost=float(order_cost(price, leg["qty"], is_buy, COST_SEGMENT[leg["type"]], self.rates)))
                    hit = True
        for position in self.state["open"]:
            for leg in position["legs"]:
                if leg["key"] == key and "exit" not in leg and leg["last"] != price:
                    leg["last"] = price
                    hit = True
        if not hit:
            return
        if any(l["key"] == key and segment_open(l["segment"], moment) for l in self.plan["legs"]):
            self._typed_exits(moment, key, price)
        self.state["ticks"] += 1
        self.state["last_tick"] = stamp
        self.dirty = True
        self._fill(moment)
        # prices outside trading hours (pre-open, closing session) update the display but never trigger an exit
        if any(l["key"] == key and segment_open(l["segment"], moment) for l in self.plan["legs"]):
            self._check_limits(moment)
        self.advance(moment)

    def _position_pnl(self, position: dict) -> float:
        return sum((1 if l["action"] == "BUY" else -1) * (l.get("exit", l["last"]) - l["entry"]) * l["qty"] for l in position["legs"])

    def _check_limits(self, moment: datetime) -> None:
        stop, target = self.plan.get("stop_loss"), self.plan.get("target")
        for position in list(self.state["open"]):
            pnl = self._position_pnl(position)
            if stop and pnl <= -float(stop):
                self._exit_all(moment, position, "stop")
            elif target and pnl >= float(target):
                self._exit_all(moment, position, "target")

    # exits
    def _typed_exits(self, moment: datetime, key: str, price: float) -> None:
        """A stop or target price typed by hand on one leg closes that leg at the tick that reaches it; the other legs stay."""
        closed = False
        for position in self.state["open"]:
            for leg in position["legs"]:
                if leg["key"] != key or "exit" in leg:
                    continue
                reason = leg_levels.level_hit(leg, price)
                if reason:
                    self._close_leg(moment, leg, price, reason)
                    word = "stop" if reason == "manual_stop" else "target"
                    net = leg["pnl"] - leg["entry_cost"] - leg["exit_cost"]
                    self.log(moment, "exit", f"Your {word} hit: {'SELL' if leg['action'] == 'BUY' else 'BUY'} {leg_levels.leg_name(leg)} @ {price:.2f} "
                                             f"(entry {leg['entry']:.2f}), leg net {net:,.2f}")
                    closed = True
        if closed:
            self._archive(moment)

    def set_leg_levels(self, moment: datetime, position: dict, number: int, stop: Optional[float], target: Optional[float]) -> dict:
        """A stop and target price typed by hand for one open leg; see leg_levels."""
        return leg_levels.set_levels(self, moment, position, number, stop, target)

    def _close_leg(self, moment: datetime, leg: dict, price: float, reason: str, settled: bool = False) -> None:
        is_buy = leg["action"] == "BUY"
        cost = 0.0 if settled else float(order_cost(price, leg["qty"], not is_buy, COST_SEGMENT[leg["type"]], self.rates))
        leg.update(exit=float(price), exit_ts=moment.isoformat(timespec="seconds"), reason=reason, exit_cost=cost, pnl=(1 if is_buy else -1) * (price - leg["entry"]) * leg["qty"])
        self.state["realized_today"] += leg["pnl"] - cost
        self.dirty = True

    def _exit_all(self, moment: datetime, position: dict, reason: str) -> None:
        for leg in position["legs"]:
            if "exit" not in leg:
                self._close_leg(moment, leg, leg["last"], reason)
        self._archive(moment)

    def square_off_leg(self, moment: datetime, position: dict, number: int, price: Optional[float]) -> float:
        """Close one leg by hand at the given bid (bought leg) or ask (sold leg), else at its last price."""
        from .paper import leg_square_off_text
        leg = position["legs"][number]
        self._close_leg(moment, leg, price if price else leg["last"], "manual_square_off")
        self.log(moment, "square_off", leg_square_off_text(leg, bool(price)))
        self._archive(moment)
        return leg["exit"]

    def _archive(self, moment: datetime) -> None:
        still = []
        for position in self.state["open"]:
            if all("exit" in leg for leg in position["legs"]):
                gross = sum(l["pnl"] for l in position["legs"])
                costs = sum(l["entry_cost"] + l["exit_cost"] for l in position["legs"])
                reasons = list(dict.fromkeys(l["reason"] for l in sorted(position["legs"], key=lambda x: x["exit_ts"])))
                self.state["closed"].append({**position, "exit_ts": moment.isoformat(timespec="seconds"), "exit_reason": "+".join(reasons),
                                             "gross_pnl": round(gross, 2), "costs": round(costs, 2), "net_pnl": round(gross - costs, 2)})
                self.log(moment, "exit", f"Paper exit ({'+'.join(reasons)}): net {gross - costs:,.2f}")
            else:
                still.append(position)
        self.state["open"] = still
        if not self.state["open"] and not self.state["pending"] and self.state["closed"]:
            self.state["finished"] = True

    def advance(self, moment: datetime) -> None:
        """Exit at the set time, and settle legs that have reached the end of their expiry day."""
        day, label = moment.date().isoformat(), _hhmm(moment)
        for position in list(self.state["open"]):
            live = [l for l in position["legs"] if "exit" not in l]
            if position.get("exit_after") and moment >= datetime.fromisoformat(position["exit_after"]) and all(segment_open(l["segment"], moment) for l in live):
                self._exit_all(moment, position, "time")
                continue
            for leg in position["legs"]:
                if "exit" in leg or not leg.get("expiry"):
                    continue
                if day > leg["expiry"] or (day == leg["expiry"] and label > session_end(leg["segment"], day)):
                    spot = self.state["spot"].get(leg["underlying"])
                    if leg["type"] in ("CE", "PE") and spot:
                        value = max(spot - leg["strike"], 0.0) if leg["type"] == "CE" else max(leg["strike"] - spot, 0.0)
                        self._close_leg(moment, leg, value, "expiry", settled=True)
                    else:
                        self._close_leg(moment, leg, leg["last"], "expiry", settled=True)
            self._archive(moment)
        if self.state["day"]:
            self.state["daily"][self.state["day"]] = round(self.state["realized_today"] + self.unrealized(), 2)

    def unrealized(self) -> float:
        return float(sum((1 if l["action"] == "BUY" else -1) * (l["last"] - l["entry"]) * l["qty"] for p in self.state["open"] for l in p["legs"] if "exit" not in l))

    def stop(self, moment: datetime) -> None:
        for position in list(self.state["open"]):
            for leg in position["legs"]:
                if "exit" not in leg:
                    self._close_leg(moment, leg, leg["last"], "session_stopped")
        if self.state["pending"]:
            self.log(moment, "skip", "Stopped before every leg had a live price, so the trade was not entered")
        self.state["pending"] = []
        self._archive(moment)
        self.log(moment, "stopped", "Manual trade stopped")


def margin_status(plan: dict, state: Dict[str, Any]) -> Dict[str, Optional[float]]:
    """Estimated exchange margin of the open legs, grouped by underlying, against the capital you set."""
    used = 0.0
    by_underlying: Dict[str, List[dict]] = {}
    for position in state["open"]:
        for leg in position["legs"]:
            if "exit" not in leg:
                by_underlying.setdefault(leg["underlying"], []).append(leg)
    # Legs of different expiries on one underlying offset each other (calendar spread), except on the expiry day of
    # any of them, when exchanges remove that benefit; then each expiry is margined on its own.
    groups: Dict[Any, List[dict]] = {}
    for underlying, items in by_underlying.items():
        expiries = {l.get("expiry") for l in items if l["type"] != "EQ"}
        if state.get("day") in expiries:
            for leg in items:
                groups.setdefault((underlying, leg.get("expiry")), []).append(leg)
        else:
            groups[(underlying, None)] = items
    meta = {l["underlying"]: l for l in plan["legs"]}
    configured = instruments()
    for (underlying, _), legs in groups.items():
        info = meta.get(underlying, {})
        spot = state.get("spot", {}).get(underlying)
        used += sum(l["last"] * l["qty"] for l in legs if l["type"] == "EQ")
        # margined at today's price: as expiry nears and premiums shrink, the cover they give shrinks and margin rises
        derivs = [{"action": l["action"], "type": l["type"], "strike": l["strike"] or (spot or l["last"]), "qty": l["qty"], "price": l.get("last", l["entry"])} for l in legs if l["type"] != "EQ"]
        if derivs:
            config = configured.get(underlying) or DEFAULT_RATES.get(info.get("underlying_type") or "", DEFAULT_RATES["EQUITY"])
            expiry_day = any(l.get("expiry") == state.get("day") for l in legs)
            used += estimate_margin(underlying, derivs, spot, expiry_day, config=config)
    capital = plan.get("capital")
    utilisation = round(100.0 * used / float(capital), 2) if capital else None
    return {"margin_allocated": float(capital) if capital else None, "margin_used": round(used, 2), "margin_utilisation": utilisation, "margin_basis": "estimated"}

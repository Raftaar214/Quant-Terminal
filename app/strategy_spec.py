"""Parse and validate strategy JSON (the bt-strategy-config format).

Anything the engine cannot simulate faithfully is rejected with a clear message rather
than being silently ignored.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional, Tuple

from .config import instruments

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
STRIKE_RULES = {"atm_offset", "atm_points", "premium", "pct_straddle", "straddle_mult", "iv_move", "delta"}
UNSUPPORTED_BLOCKS = {
    "gift_cr": "GIFT conversion/reversion entries, which need GIFT Nifty candles",
    "gift_flow": "GIFT conversion/reversion entries, which need GIFT Nifty candles",
}
ORB_OFF_VALUES = {"mode": "intraday", "signal": "spot", "partial_mode": "none", "spread_width": None, "net_delta": None, "hold_days": None,
                  "instrument_stop_pct": None, "breakeven_after": None, "trail_distance": None, "partial_value": None, "partial_pct": None}


class SpecError(ValueError):
    """The strategy is invalid or uses a feature the engine does not support."""


def to_minutes(hhmm: str) -> int:
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def from_minutes(value: int) -> str:
    return f"{value // 60:02d}:{value % 60:02d}"


def _time(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _HHMM.match(value):
        raise SpecError(f"{what}: time must be HH:MM, got {value!r}")
    if not to_minutes("09:00") <= to_minutes(value) <= to_minutes("23:59"):
        raise SpecError(f"{what}: {value} is outside market hours 09:00-23:59")
    return value


def _number(value: Any, what: str, low: Optional[float] = None, high: Optional[float] = None) -> float:
    if isinstance(value, bool) or value is None:
        raise SpecError(f"{what} must be a number")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise SpecError(f"{what} must be a number") from None
    if not math.isfinite(number):
        raise SpecError(f"{what} must be a finite number")
    if low is not None and number < low:
        raise SpecError(f"{what} must be at least {low}")
    if high is not None and number > high:
        raise SpecError(f"{what} must be at most {high}")
    return number


@dataclass(frozen=True)
class StrikeRule:
    rule: str
    n: int = 0
    points: float = 0.0
    premium: Optional[float] = None
    pct: Optional[float] = None
    min_premium: float = 0.0
    match: str = "nearest_ge"
    y: float = 1.0
    z: float = 1.0
    delta: Optional[float] = None
    tolerance: Optional[float] = 5.0


@dataclass(frozen=True)
class LegSpec:
    action: str
    type: str
    lots: float
    strike: StrikeRule

    @property
    def sign(self) -> int:
        return 1 if self.action == "BUY" else -1


@dataclass(frozen=True)
class EntryGroup:
    times: Tuple[str, ...]
    legs: Tuple[LegSpec, ...]

    @property
    def total_leg_lots(self) -> float:
        return sum(leg.lots for leg in self.legs)


@dataclass(frozen=True)
class SymbolConfig:
    symbol: str
    margin_per_qty: Optional[float] = None
    capital: Optional[float] = None
    lots_per_entry: Optional[float] = None
    margin_per_lot: Optional[float] = None
    margin_per_structure: Optional[Tuple[float, ...]] = None

    @property
    def has_margin(self) -> bool:
        return bool(self.margin_per_qty or self.margin_per_lot or self.margin_per_structure)


@dataclass(frozen=True)
class OrbSpec:
    range_start: str = "09:15"
    range_minutes: int = 15
    timeframe: int = 1
    direction: str = "both"
    instrument: str = "short_option"
    strike: Optional[StrikeRule] = None
    lots: float = 1.0
    buffer: float = 0.0
    range_min: Optional[float] = None
    range_max: Optional[float] = None
    last_entry: str = "14:30"
    exit_time: str = "15:15"
    max_trades_per_day: int = 1
    reverse_on_opposite: bool = False
    reset_inside: bool = False
    signal_stop: str = "none"
    stop_trigger: str = "close"
    premium_stop_x: Optional[float] = None
    target_mode: str = "none"
    target_value: Optional[float] = None
    option_trail_pct: Optional[float] = None
    weekdays: Tuple[int, ...] = ()
    dte_min: Optional[int] = None
    dte_max: Optional[int] = None


@dataclass(frozen=True)
class PremiumTriggerSpec:
    rise_from_low_pct: float = 5.0
    first_sale: bool = False
    max_sales: int = 10
    day_stop_pct: Optional[float] = None
    day_target_pct: Optional[float] = None


@dataclass(frozen=True)
class CodeSpec:
    file: str
    params: Tuple[Tuple[str, str], ...] = ()


@dataclass
class StrategySpec:
    name: str
    symbols: List[SymbolConfig]
    groups: List[EntryGroup]
    expiry_which: str = "current_week"
    entry_dte: Tuple[int, ...] = ()
    calendar_days_before_expiry: Optional[int] = None
    weekdays: Tuple[int, ...] = ()
    atm_source: str = "forward"
    stop_mode: str = "none"
    stop_multiplier: Optional[float] = None
    stop_amount: Optional[float] = None
    stop_pct: Optional[float] = None
    target_mode: str = "none"
    target_k: Optional[float] = None
    target_pct: Optional[float] = None
    exit_kind: str = "to_expiry"
    intraday_at: Optional[str] = None
    hold_days: Optional[int] = None
    exit_at: Optional[str] = None
    settle_at: Optional[str] = None
    daily_limit_pct: Optional[float] = None
    iv_min: Optional[float] = None
    iv_max: Optional[float] = None
    fill_buffer_min: int = 5
    lots_per_entry: float = 1.0
    capital: Optional[float] = None
    slippage_pct: float = 0.0
    slippage_min_points: float = 0.0
    brokerage_per_order: float = 0.0
    multi_symbol: str = "portfolio"
    risk_free_pct: float = 6.0
    move_after_decay_pct: Optional[float] = None
    move_to_pct: Optional[float] = None
    delta_exit_mode: str = "none"
    delta_exit_level: Optional[float] = None
    delta_exit_multiple: Optional[float] = None
    orb: Optional[OrbSpec] = None
    premium_trigger: Optional[PremiumTriggerSpec] = None
    code: Optional[CodeSpec] = None
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def dynamic(self) -> bool:
        """Entries are decided bar by bar instead of on a fixed schedule."""
        return bool(self.orb or self.premium_trigger or self.code)

    def symbol_config(self, symbol: str) -> SymbolConfig:
        for item in self.symbols:
            if item.symbol == symbol:
                return item
        raise SpecError(f"{symbol} is not part of this strategy")

    def lots_multiplier(self, symbol: str) -> float:
        own = self.symbol_config(symbol).lots_per_entry
        return float(own) if own else self.lots_per_entry

    def units_per_day(self) -> float:
        """Total leg lots across all scheduled entries in a day."""
        return float(sum(len(group.times) * group.total_leg_lots for group in self.groups))


def _strike(raw: Any, what: str) -> StrikeRule:
    if not isinstance(raw, dict):
        raise SpecError(f"{what}: strike rule is missing")
    rule = raw.get("rule")
    if rule not in STRIKE_RULES:
        raise SpecError(f"{what}: unsupported strike rule {rule!r}")
    match = raw.get("match") or "nearest_ge"
    if match not in ("nearest_ge", "closest"):
        raise SpecError(f"{what}: match must be nearest_ge or closest")
    tolerance = raw.get("tolerance", 5.0)
    parsed = StrikeRule(
        rule=rule,
        n=int(_number(raw.get("n") or 0, f"{what}.n")),
        points=_number(raw.get("points") or 0, f"{what}.points"),
        premium=None if raw.get("premium") is None else _number(raw["premium"], f"{what}.premium", 0),
        pct=None if raw.get("pct") is None else _number(raw["pct"], f"{what}.pct", 0),
        min_premium=_number(raw.get("min_premium") or 0, f"{what}.min_premium", 0),
        match=match,
        y=_number(raw.get("y", 1.0) if raw.get("y") is not None else 1.0, f"{what}.y"),
        z=_number(raw.get("z", 1.0) if raw.get("z") is not None else 1.0, f"{what}.z"),
        delta=None if raw.get("delta") is None else _number(raw["delta"], f"{what}.delta"),
        tolerance=None if tolerance is None else _number(tolerance, f"{what}.tolerance", 0),
    )
    if rule == "delta" and not (parsed.delta is not None and 0 < parsed.delta < 50):
        raise SpecError(f"{what}: delta must be between 0 and 50 (10 means 0.10)")
    if rule == "premium" and not (parsed.premium and parsed.premium > 0):
        raise SpecError(f"{what}: premium must be greater than 0")
    if rule == "pct_straddle" and not (parsed.pct and parsed.pct > 0):
        raise SpecError(f"{what}: pct must be greater than 0")
    if rule == "straddle_mult" and parsed.y <= 0:
        raise SpecError(f"{what}: y must be greater than 0")
    if rule == "iv_move" and parsed.z <= 0:
        raise SpecError(f"{what}: z must be greater than 0")
    return parsed


def _legs(raw: Any, what: str) -> Tuple[LegSpec, ...]:
    if not isinstance(raw, dict):
        raise SpecError(f"{what}: legs are missing")
    preset = raw.get("preset", "custom")
    if preset in ("straddle", "strangle"):
        base = {"rule": "atm_offset", "n": 0} if preset == "straddle" else raw.get("strike")
        items = [
            {"action": "SELL", "type": "CE", "lots": 1, "strike": raw.get("ce_strike") or base},
            {"action": "SELL", "type": "PE", "lots": 1, "strike": raw.get("pe_strike") or base},
        ]
    elif preset == "custom":
        items = raw.get("list") or []
    else:
        raise SpecError(f"{what}: leg preset {preset!r} is not supported, use custom legs")
    if not items:
        raise SpecError(f"{what}: at least one leg is required")
    legs: List[LegSpec] = []
    for number, item in enumerate(items, 1):
        label = f"{what} leg {number}"
        if item.get("action") not in ("BUY", "SELL"):
            raise SpecError(f"{label}: action must be BUY or SELL")
        if item.get("type") not in ("CE", "PE"):
            raise SpecError(f"{label}: only CE and PE option legs are supported")
        lots = _number(item.get("lots", 1), f"{label} lots", 0)
        if lots <= 0:
            raise SpecError(f"{label}: lots must be greater than 0")
        legs.append(LegSpec(item["action"], item["type"], lots, _strike(item.get("strike"), label)))
    return tuple(legs)


def _schedule(raw: Any, what: str) -> Tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise SpecError(f"{what}: schedule needs at least one window")
    times = set()
    for window in raw:
        start = to_minutes(_time(window.get("start"), f"{what} start"))
        end = to_minutes(_time(window.get("end"), f"{what} end"))
        every = int(_number(window.get("every_min", 1), f"{what} every_min", 1))
        if end < start:
            raise SpecError(f"{what}: end {window.get('end')} is before start {window.get('start')}")
        times.update(from_minutes(x) for x in range(start, end + 1, every))
    return tuple(sorted(times, key=to_minutes))


def _symbol_from_source(source: Optional[str], fallback: Optional[str]) -> str:
    name = (source.split("_")[0] if source else fallback or "").upper()
    if name not in instruments():
        raise SpecError(f"Instrument {name or '(blank)'} is not configured in config/instruments.json")
    return name


def unwrap(document: Dict[str, Any]) -> Dict[str, Any]:
    """Accept either an exported strategy file or a bare strategy object."""
    if not isinstance(document, dict):
        raise SpecError("Strategy must be a JSON object")
    if document.get("format") == "bt-strategy-config":
        inner = document.get("strategy")
        if not isinstance(inner, dict):
            raise SpecError("Strategy file has no 'strategy' section")
        return inner
    return document


def _orb(raw: Dict[str, Any]) -> OrbSpec:
    for key, off in ORB_OFF_VALUES.items():
        if raw.get(key, off) not in (off, None, 0, 0.0, False):
            raise SpecError(f"ORB setting {key} is not supported")
    instrument = raw.get("instrument", "short_option")
    if instrument not in ("short_option", "long_option", "future"):
        raise SpecError("ORB instrument must be short option, long option or future")
    direction = raw.get("direction", "both")
    if direction not in ("both", "long", "short"):
        raise SpecError("ORB direction must be both, long or short")
    signal_stop = raw.get("signal_stop", "none")
    if signal_stop not in ("none", "range_other_side"):
        raise SpecError("ORB signal stop must be none or the other side of the range")
    stop_trigger = raw.get("stop_trigger", "close")
    if stop_trigger not in ("close", "touch"):
        raise SpecError("ORB stop trigger must be close or touch")
    target_mode = raw.get("target_mode", "none")
    if target_mode not in ("none", "premium_multiple"):
        raise SpecError("ORB target must be none or a premium multiple")
    if target_mode == "premium_multiple":
        _number(raw.get("target_value"), "ORB target multiple", 0)
    strike = None
    if instrument != "future":
        strike_raw = dict(raw.get("strike") or {})
        if strike_raw.get("rule") == "delta" and strike_raw.get("delta") is not None and float(strike_raw["delta"]) < 1:
            strike_raw["delta"] = float(strike_raw["delta"]) * 100.0
        strike = _strike(strike_raw, "ORB strike")
    optional = lambda key, what: None if raw.get(key) is None else _number(raw[key], what, 0)
    minutes = int(_number(raw.get("range_minutes", 15), "ORB range minutes", 1, 375))
    frame = int(_number(raw.get("timeframe", 1), "ORB timeframe", 1, 60))
    return OrbSpec(
        range_start=_time(raw.get("range_start", "09:15"), "ORB range start"), range_minutes=minutes, timeframe=frame, direction=direction,
        instrument=instrument, strike=strike, lots=_number(raw.get("lots", 1), "ORB lots", 0), buffer=_number(raw.get("buffer") or 0, "ORB buffer", 0),
        range_min=optional("range_min", "ORB minimum range"), range_max=optional("range_max", "ORB maximum range"),
        last_entry=_time(raw.get("last_entry", "14:30"), "ORB last entry"), exit_time=_time(raw.get("exit_time", "15:15"), "ORB exit time"),
        max_trades_per_day=int(_number(raw.get("max_trades_per_day", 1), "ORB trades per day", 1)),
        reverse_on_opposite=bool(raw.get("reverse_on_opposite")), reset_inside=bool(raw.get("reset_inside")), signal_stop=signal_stop, stop_trigger=stop_trigger,
        premium_stop_x=optional("premium_stop_x", "ORB premium stop"), target_mode=target_mode, target_value=optional("target_value", "ORB target"),
        option_trail_pct=optional("option_trail_pct", "ORB option trail"), weekdays=tuple(int(x) for x in raw.get("weekdays") or []),
        dte_min=None if raw.get("dte_min") is None else int(raw["dte_min"]), dte_max=None if raw.get("dte_max") is None else int(raw["dte_max"]))


def _premium_trigger(raw: Dict[str, Any]) -> PremiumTriggerSpec:
    if raw.get("rise_over_pct") is not None or raw.get("rise_over_min") is not None:
        raise SpecError("Premium trigger rise-over settings are not supported")
    mode = raw.get("day_stop_mode") or "none"
    if mode not in ("none", "pct"):
        raise SpecError("Premium trigger day stop must be none or a percent")
    rise = _number(raw.get("rise_from_low_pct"), "Premium rise from low", 0)
    if rise <= 0:
        raise SpecError("Premium rise from low must be greater than 0")
    return PremiumTriggerSpec(rise, bool(raw.get("first_sale")), int(_number(raw.get("max_sales", 10), "Maximum sales", 1)),
                              _number(raw.get("day_stop_value"), "Day stop percent", 0) if mode == "pct" else None,
                              None if raw.get("day_target_pct") is None else _number(raw["day_target_pct"], "Day target percent", 0))


def _code(raw: Dict[str, Any]) -> CodeSpec:
    name = str(raw.get("file") or "")
    if not name or re.search(r"[\\/]", name) or name.startswith("."):
        raise SpecError("Choose a code file for this strategy")
    params = raw.get("params") or {}
    if not isinstance(params, dict):
        raise SpecError("Code parameters must be name and value pairs")
    clean = []
    for key, value in params.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,40}", str(key)):
            raise SpecError(f"Parameter name {key!r} may use only letters, numbers and underscores")
        text = str(value)
        if re.search(r"\s", text):
            raise SpecError(f"Parameter {key} must not contain spaces")
        clean.append((str(key), text))
    return CodeSpec(name, tuple(clean))


def _structure_margin(value: Any) -> Optional[Tuple[float, ...]]:
    return None if not value else tuple(_number(x, "Margin per structure", 0) for x in value)


def with_symbols(spec: StrategySpec, symbols) -> StrategySpec:
    """Add instruments ticked for a run that the strategy does not list, sized like its first instrument."""
    configured = instruments()
    known = {item.symbol for item in spec.symbols}
    for symbol in symbols:
        if symbol not in configured:
            raise SpecError(f"{symbol} is not configured in config/instruments.json")
        if symbol not in known:
            spec.symbols.append(replace(spec.symbols[0], symbol=symbol))
            known.add(symbol)
    return spec


def parse_strategy(document: Dict[str, Any]) -> StrategySpec:
    raw = unwrap(document)
    for key, label in UNSUPPORTED_BLOCKS.items():
        if raw.get(key):
            raise SpecError(f"This strategy uses {label}, which this engine does not support")
    delta_exit = raw.get("delta_exit") or {}
    delta_mode = delta_exit.get("mode") or "none"
    if delta_mode not in ("none", "level", "multiple"):
        raise SpecError("Delta exit must be none, level or multiple")
    delta_level = _number(delta_exit.get("level"), "Delta exit level", 0, 100) if delta_mode == "level" else None
    delta_multiple = _number(delta_exit.get("multiple"), "Delta exit multiple", 1) if delta_mode == "multiple" else None

    name = str(raw.get("name") or "").strip()
    if not name:
        raise SpecError("Strategy name is required")

    main = _symbol_from_source(raw.get("data_source"), raw.get("underlying"))
    symbols = [SymbolConfig(main, raw.get("margin_per_qty"), raw.get("capital"), None, raw.get("margin_per_lot"), _structure_margin(raw.get("margin_per_structure")))]
    for extra in raw.get("extra_symbols") or []:
        symbol = _symbol_from_source(extra.get("data_source"), extra.get("underlying"))
        if symbol in {item.symbol for item in symbols}:
            raise SpecError(f"{symbol} is listed twice")
        symbols.append(SymbolConfig(symbol, extra.get("margin_per_qty"), extra.get("capital"), extra.get("lots_per_entry"),
                                    extra.get("margin_per_lot"), _structure_margin(extra.get("margin_per_structure"))))

    orb = _orb(raw["orb"]) if raw.get("orb") else None
    trigger = _premium_trigger(raw["premium_trigger"]) if raw.get("premium_trigger") else None
    code = _code(raw["code"]) if raw.get("code") else None
    if sum(1 for item in (orb, trigger, code) if item) > 1:
        raise SpecError("Choose only one of ORB, premium trigger or code strategy")
    groups: List[EntryGroup] = []
    if not (orb or code):
        groups = [EntryGroup(_schedule(raw.get("schedule"), "Entry schedule"), _legs(raw.get("legs"), "Entry"))]
        for number, item in enumerate(raw.get("structures") or [], 1):
            label = f"Structure {number}"
            groups.append(EntryGroup(_schedule(item.get("schedule"), label), _legs(item.get("legs"), label)))
    if trigger and len(groups) > 1:
        raise SpecError("Premium trigger strategies use a single entry structure")

    expiry_which = (raw.get("expiry") or {}).get("which", "current_week")
    if expiry_which not in ("current_week", "next_week", "current_month"):
        raise SpecError(f"Unsupported expiry choice {expiry_which!r}")

    entry_days = raw.get("entry_days") or {}
    dte = tuple(int(_number(x, "entry_days.dte", 0)) for x in entry_days.get("dte") or [])
    weekdays = tuple(int(_number(x, "entry_days.weekdays", 0, 6)) for x in entry_days.get("weekdays") or [])
    before = entry_days.get("calendar_days_before_expiry")
    before = None if before is None else int(_number(before, "calendar_days_before_expiry", 0, 60))

    atm_source = raw.get("atm_source", "forward")
    if atm_source not in ("forward", "spot"):
        raise SpecError("atm_source must be forward or spot")

    stop = raw.get("stop") or {}
    stop_mode = stop.get("mode") or "none"
    if stop_mode not in ("none", "per_leg", "combined", "points", "credit_pct"):
        raise SpecError(f"Unsupported stop mode {stop_mode!r}")
    multiplier = stop.get("multiplier")
    if stop_mode in ("per_leg", "combined"):
        multiplier = _number(multiplier, "Stop multiplier")
        if multiplier <= 1:
            raise SpecError("Stop multiplier must be greater than 1")
    amount = stop.get("amount")
    if stop_mode == "points":
        amount = _number(amount, "Stop amount")
        if amount <= 0:
            raise SpecError("Stop amount must be greater than 0")
    stop_pct = stop.get("pct")
    if stop_mode == "credit_pct":
        stop_pct = _number(stop_pct, "Stop percent of credit")
        if stop_pct <= 0:
            raise SpecError("Stop percent of credit must be greater than 0")

    move_after, move_to = stop.get("move_after_decay_pct"), stop.get("move_to_pct")
    if (move_after is None) != (move_to is None):
        raise SpecError("Moved stop needs both the decay percent and the new stop percent")
    if move_after is not None:
        if stop_mode != "per_leg":
            raise SpecError("Moved stop works with a per leg stop")
        move_after, move_to = _number(move_after, "Moved stop decay", 0, 100), _number(move_to, "Moved stop level", 0)
        if move_after <= 0:
            raise SpecError("Moved stop decay must be greater than 0")

    target = raw.get("target") or {}
    target_mode = target.get("mode") or "none"
    if target_mode not in ("none", "combined_decay", "credit_pct"):
        raise SpecError(f"Unsupported target mode {target_mode!r}")
    target_k = target.get("k")
    if target_mode == "combined_decay":
        target_k = _number(target_k, "Target decay k")
        if not 0 < target_k < 1:
            raise SpecError("Target decay k must be between 0 and 1")
    target_pct = target.get("pct")
    if target_mode == "credit_pct":
        target_pct = _number(target_pct, "Target percent of credit")
        if target_pct <= 0:
            raise SpecError("Target percent of credit must be greater than 0")

    exit_raw = dict(raw.get("exit") or {})
    if orb:
        exit_raw = {"intraday_at": orb.exit_time}
    modes = [exit_raw.get("intraday_at") is not None, exit_raw.get("hold") is not None, exit_raw.get("hold_days") is not None]
    if sum(modes) != 1:
        raise SpecError("Exit: choose exactly one of intraday time, hold to expiry or hold days")
    intraday_at = hold_days = exit_at = settle_at = None
    if modes[0]:
        exit_kind, intraday_at = "intraday", _time(exit_raw["intraday_at"], "Exit time")
        first = min((to_minutes(t) for group in groups for t in group.times), default=0)
        if to_minutes(intraday_at) <= first:
            raise SpecError("Exit time must be after the first scheduled entry")
    elif modes[1]:
        if exit_raw["hold"] != "to_expiry":
            raise SpecError("Exit hold must be to_expiry")
        exit_kind = "to_expiry"
        if exit_raw.get("settle_at") is not None:
            settle_at = _time(exit_raw["settle_at"], "Settlement time")
    else:
        exit_kind = "hold_days"
        hold_days = int(_number(exit_raw["hold_days"], "Hold days", 1))
        exit_at = _time(exit_raw.get("at"), "Hold days exit time")

    limit = (raw.get("daily_limit") or {}).get("max_loss_pct")
    limit = None if limit is None else _number(limit, "Daily loss limit", 0)
    if limit == 0:
        limit = None

    entry_filter = raw.get("entry_filter") or {}
    iv_min, iv_max = entry_filter.get("atm_iv_min"), entry_filter.get("atm_iv_max")
    if iv_min is not None and iv_max is not None and float(iv_min) > float(iv_max):
        raise SpecError("Minimum ATM IV must not exceed maximum ATM IV")

    costs = raw.get("costs") or {}
    capital = raw.get("capital")
    capital = None if capital is None else _number(capital, "Capital", 0)
    if capital == 0:
        raise SpecError("Capital must be greater than 0")
    if capital is None and (orb or code) and not all(item.capital or item.margin_per_lot for item in symbols):
        raise SpecError("Set capital for this strategy")
    if capital is None and not all(item.capital or item.has_margin for item in symbols):
        missing = [item.symbol for item in symbols if not (item.capital or item.has_margin)]
        raise SpecError(f"Set capital, or margin per quantity for {', '.join(missing)}")
    for item in symbols:
        if item.margin_per_structure and len(item.margin_per_structure) != len(groups):
            raise SpecError(f"{item.symbol}: give one margin value for each entry structure")

    multi = raw.get("multi_symbol") or "portfolio"
    if multi not in ("portfolio", "separate"):
        raise SpecError("multi_symbol must be portfolio or separate")

    lots_per_entry = _number(raw.get("lots_per_entry", 1) or 1, "Lots per entry", 0)
    if lots_per_entry <= 0:
        raise SpecError("Lots per entry must be greater than 0")

    return StrategySpec(
        name=name,
        symbols=symbols,
        groups=groups,
        expiry_which=expiry_which,
        entry_dte=dte,
        calendar_days_before_expiry=before,
        weekdays=weekdays,
        atm_source=atm_source,
        stop_mode=stop_mode,
        stop_multiplier=multiplier if stop_mode in ("per_leg", "combined") else None,
        stop_amount=amount if stop_mode == "points" else None,
        stop_pct=stop_pct if stop_mode == "credit_pct" else None,
        target_mode=target_mode,
        target_k=target_k if target_mode == "combined_decay" else None,
        target_pct=target_pct if target_mode == "credit_pct" else None,
        exit_kind=exit_kind,
        intraday_at=intraday_at,
        hold_days=hold_days,
        exit_at=exit_at,
        settle_at=settle_at,
        daily_limit_pct=limit,
        iv_min=None if iv_min is None else _number(iv_min, "Minimum ATM IV", 0),
        iv_max=None if iv_max is None else _number(iv_max, "Maximum ATM IV", 0),
        fill_buffer_min=int(_number(raw.get("fill_buffer_min", 5), "Fill buffer", 1, 15)),
        lots_per_entry=lots_per_entry,
        capital=capital,
        slippage_pct=_number(costs.get("slippage_pct", 0) or 0, "Slippage percent", 0, 100),
        slippage_min_points=_number(costs.get("slippage_min_points", 0) or 0, "Minimum slippage", 0),
        brokerage_per_order=_number(costs.get("brokerage_per_order", 0) or 0, "Brokerage per order", 0),
        multi_symbol=multi,
        risk_free_pct=_number(raw.get("risk_free_pct", 6.0) or 0, "Risk free rate", 0, 100),
        move_after_decay_pct=move_after,
        move_to_pct=move_to,
        delta_exit_mode=delta_mode,
        delta_exit_level=delta_level,
        delta_exit_multiple=delta_multiple,
        orb=orb,
        premium_trigger=trigger,
        code=code,
        raw=raw,
    )


def _strike_text(rule: StrikeRule) -> str:
    if rule.rule == "delta" and rule.delta is not None:
        if rule.tolerance is None:
            return f"{rule.delta:g} delta (nearest)"
        return f"{rule.delta:g} delta (taken only from {max(rule.delta - rule.tolerance, 0):g} to {rule.delta + rule.tolerance:g}, else skipped)"
    if rule.rule == "atm_offset":
        return "ATM" if not rule.n else f"ATM{rule.n:+d} strikes"
    if rule.rule == "premium" and rule.premium is not None:
        return f"premium at least {rule.premium:g}" if rule.match == "nearest_ge" else f"premium nearest {rule.premium:g}"
    if rule.rule == "pct_straddle" and rule.pct is not None:
        floor = f" (min premium {rule.min_premium:g})" if rule.min_premium else ""
        side = "at least" if rule.match == "nearest_ge" else "nearest"
        return f"premium {side} {rule.pct:g}% of the ATM straddle{floor}"
    return rule.rule.replace("_", " ")


def _times_text(times: Tuple[str, ...]) -> str:
    if len(times) == 1:
        return f"at {times[0]}"
    steps = {to_minutes(b) - to_minutes(a) for a, b in zip(times, times[1:])}
    if len(steps) == 1:
        return f"{times[0]} to {times[-1]} every {steps.pop()} min ({len(times)} entries)"
    return ", ".join(times)


def describe(spec: StrategySpec) -> List[Tuple[str, str]]:
    """The rules of a strategy as (label, text) rows, for the forward test page."""
    rows: List[Tuple[str, str]] = []
    lots = ", ".join(f"{s.symbol} {(s.lots_per_entry or spec.lots_per_entry):g} lot" for s in spec.symbols)
    rows.append(("Instruments", lots + (" (portfolio: lots shared between instruments)" if spec.multi_symbol == "portfolio" and len(spec.symbols) > 1 else "")))
    which = spec.expiry_which.replace("_", " ").capitalize()
    if spec.entry_dte:
        days = "only on expiry day" if spec.entry_dte == (0,) else f"{', '.join(str(d) for d in spec.entry_dte)} trading days before expiry"
    elif spec.calendar_days_before_expiry is not None:
        days = f"once, within {spec.calendar_days_before_expiry} days of expiry"
    else:
        days = "every day"
    rows.append(("Days", f"{which} expiry, {days}"))
    if spec.dynamic:
        rows.append(("Entries", "decided minute by minute by the strategy's own trigger"))
    for number, group in enumerate(spec.groups, 1):
        legs = ", ".join(f"{l.action} {l.type} {_strike_text(l.strike)}" + (f" x{l.lots:g}" if l.lots != 1 else "") for l in group.legs)
        rows.append((f"Entry {number}", f"{_times_text(group.times)}: {legs}"))
    stop = {"none": "None", "per_leg": f"Each sold leg at {spec.stop_multiplier:g}x its entry price" if spec.stop_multiplier else "Per leg",
            "combined": f"Sold premium at {spec.stop_multiplier:g}x the entry premium" if spec.stop_multiplier else "Combined premium",
            "points": f"Loss of {spec.stop_amount:g} points" if spec.stop_amount else "Points", "credit_pct": f"Loss of {(spec.stop_pct or 0) * 100:g}% of the credit"}
    rows.append(("Stop", stop.get(spec.stop_mode, spec.stop_mode)))
    if spec.move_after_decay_pct is not None:
        rows.append(("Stop move", f"After {spec.move_after_decay_pct:g}% decay the stop moves to {spec.move_to_pct:g}% of entry"))
    if spec.delta_exit_mode != "none":
        rows.append(("Delta exit", f"At {spec.delta_exit_level:g} delta" if spec.delta_exit_mode == "level" else f"At {spec.delta_exit_multiple:g}x the entry delta"))
    target = {"none": "None", "combined_decay": f"Sold premium down to {spec.target_k:g}x entry" if spec.target_k else "Premium decay",
              "credit_pct": f"Profit of {(spec.target_pct or 0) * 100:g}% of the credit"}
    rows.append(("Target", target.get(spec.target_mode, spec.target_mode)))
    exit_text = {"to_expiry": "Held to expiry, settled at intrinsic value", "intraday": f"Closed the same day at {spec.intraday_at}",
                 "hold_days": f"Closed after {spec.hold_days} trading days at {spec.exit_at}"}
    rows.append(("Exit", exit_text.get(spec.exit_kind, spec.exit_kind)))
    if spec.daily_limit_pct:
        rows.append(("Daily loss limit", f"{spec.daily_limit_pct:g}% of capital"))
    if spec.iv_min is not None or spec.iv_max is not None:
        rows.append(("ATM IV filter", f"{spec.iv_min if spec.iv_min is not None else '-'} to {spec.iv_max if spec.iv_max is not None else '-'}%"))
    rows.append(("Fills", f"Next minute's first tick, slippage {spec.slippage_pct:g}% (min {spec.slippage_min_points:g} points), "
                          f"brokerage {spec.brokerage_per_order:g} per order, entry dropped if not filled in {spec.fill_buffer_min} min"))
    margins = [f"{s.symbol} {', '.join(f'{m:,.0f}' for m in s.margin_per_structure)} per structure" for s in spec.symbols if s.margin_per_structure]
    if margins:
        rows.append(("Margin", "; ".join(margins)))
    return rows

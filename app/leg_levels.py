"""A stop and a target typed by hand for one open leg of a running paper test.

Both are option prices. A sold leg stops when its price rises to the stop and books its target when the price falls to
the target; a bought leg the other way round. The levels sit on the leg itself, so they are saved with the test and come
back after a restart.
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Optional


def leg_name(leg: dict) -> str:
    if leg.get("label"):
        return str(leg["label"])
    strike = leg.get("strike")
    return f"{float(strike):g} {leg.get('type', '')}".strip() if strike is not None else str(leg.get("type", "leg"))


def level_hit(leg: dict, price: float) -> Optional[str]:
    """The exit reason when `price` reaches the leg's typed stop or target, else None."""
    sold = leg["action"] == "SELL"
    stop, target = leg.get("user_stop"), leg.get("user_target")
    if stop is not None and (price >= stop if sold else price <= stop):
        return "manual_stop"
    if target is not None and (price <= target if sold else price >= target):
        return "manual_target"
    return None


def _check(leg: dict, stop: Optional[float], target: Optional[float]) -> None:
    sold, last = leg["action"] == "SELL", float(leg.get("last") or leg["entry"])
    side = "sold" if sold else "bought"
    for label, value in (("stop", stop), ("target", target)):
        if value is not None and not (isinstance(value, (int, float)) and math.isfinite(value) and value > 0):
            raise ValueError(f"The {label} must be a price above 0")
    if stop is not None and (stop <= last if sold else stop >= last):
        raise ValueError(f"A stop for a {side} leg must be {'above' if sold else 'below'} its last price {last:.2f}; {stop:.2f} would exit at once")
    if target is not None and (target >= last if sold else target <= last):
        raise ValueError(f"A target for a {side} leg must be {'below' if sold else 'above'} its last price {last:.2f}; {target:.2f} would exit at once")


def set_levels(session, moment: datetime, position: dict, number: int, stop: Optional[float], target: Optional[float]) -> dict:
    """Check and store the typed levels of one open leg (None clears one) and log the change. Raises LookupError when the
    leg is not open and ValueError when a level is not a price or the market has already passed it."""
    if not 0 <= number < len(position["legs"]) or "exit" in position["legs"][number]:
        raise LookupError(number)
    leg = position["legs"][number]
    stop = None if stop is None else round(float(stop), 2)
    target = None if target is None else round(float(target), 2)
    before = (leg.get("user_stop"), leg.get("user_target"))
    if (stop, target) == before:
        return leg
    _check(leg, stop if stop != before[0] else None, target if target != before[1] else None)
    for key, value in (("user_stop", stop), ("user_target", target)):
        if value is None:
            leg.pop(key, None)
        else:
            leg[key] = value
    parts = [f"stop {stop:.2f}" if stop is not None else "no typed stop" + (" (the strategy's own stop applies again)" if before[0] is not None else ""),
             f"target {target:.2f}" if target is not None else "no typed target"]
    session.log(moment, "levels", f"{position['symbol']} #{position['id']} {leg['action']} {leg_name(leg)} @ {leg['entry']:.2f}: set by hand to {', '.join(parts)}")
    session.dirty = True
    return leg

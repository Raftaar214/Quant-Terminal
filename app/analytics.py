"""Strategy analysis for the leg builder, in the style of an options strategy builder.

For a set of option and future legs on one underlying it works out, at the nearest expiry:
  * net premium, price per lot, max profit and max loss (or "unlimited"), breakevens and risk / reward
  * probability of profit (POP) from a lognormal distribution at the at-the-money implied volatility
  * intrinsic value and time value of the position against the futures price
  * standalone margin (SPAN plus exposure estimate, see engine.estimate_margin) and standalone funds
  * the payoff on expiry and today (Black-76 with each leg's implied volatility) for the payoff graph

Legs that expire later than the nearest expiry are valued with Black-76 at that date.
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Dict, List, Optional

import numpy as np
from scipy.special import ndtr

from . import black76
from .config import expiry_close, instruments
from .engine import estimate_margin

YEAR_SECONDS = 365.0 * 86400.0
DEFAULT_IV = 0.15


def _close_time(segment: str, expiry: str) -> str:
    """Clock time an option stops trading on its expiry day."""
    if segment in ("MCX_FO", "NSE_COM"):
        return "23:30"
    if segment in ("NCD_FO", "BCD_FO"):
        return "12:30"
    return expiry_close("SENSEX" if segment.startswith("BSE") else "NIFTY", expiry)


def years_to(segment: str, expiry: str, now: datetime) -> float:
    if not expiry:
        return 0.0
    end = datetime.fromisoformat(f"{expiry}T{_close_time(segment, expiry)}:00")
    return max((end - now).total_seconds(), 0.0) / YEAR_SECONDS


def _sign(leg: dict) -> float:
    return 1.0 if leg["action"] == "BUY" else -1.0


def _rates(underlying: str, underlying_type: str) -> dict:
    from .legs import DEFAULT_RATES
    return instruments().get(underlying) or DEFAULT_RATES.get(underlying_type or "", DEFAULT_RATES["EQUITY"])


def analyse(legs: List[Dict[str, Any]], spot: float, now: datetime, forward: Optional[float] = None, points: int = 241) -> Dict[str, Any]:
    """legs: action, type (CE, PE, FUT), strike, expiry, segment, qty (units), lots, price, underlying, underlying_type."""
    if not legs:
        raise ValueError("Add at least one leg")
    if not spot or not math.isfinite(spot) or spot <= 0:
        raise ValueError("The underlying price is not known yet")
    if len({l.get("underlying") for l in legs}) > 1:
        raise ValueError("Analysis needs every leg on the same underlying")
    forward = float(forward) if forward and math.isfinite(forward) and forward > 0 else float(spot)
    options = [l for l in legs if l["type"] in ("CE", "PE")]
    first = min((l["expiry"] for l in legs if l.get("expiry")), default="")
    t0 = years_to(legs[0]["segment"], first, now) if first else 0.0

    # implied volatility of every option from its price
    for leg in options:
        t = years_to(leg["segment"], leg["expiry"], now)
        iv = float(black76.implied_vol(leg["price"], forward, leg["strike"], t, leg["type"] == "CE")) if t > 0 else float("nan")
        leg["_t"], leg["_iv"] = t, iv if math.isfinite(iv) else float("nan")
    # at-the-money volatility: the legs' implied volatilities by strike, interpolated at the forward price
    by_strike: Dict[float, List[float]] = {}
    for leg in options:
        if math.isfinite(leg["_iv"]) and leg["_t"] == min(l["_t"] for l in options):
            by_strike.setdefault(float(leg["strike"]), []).append(leg["_iv"])
    if by_strike:
        xs = sorted(by_strike)
        sigma = float(np.interp(forward, xs, [float(np.mean(by_strike[x])) for x in xs]))
    else:
        sigma = DEFAULT_IV
    for leg in options:
        if not math.isfinite(leg["_iv"]):
            leg["_iv"] = sigma

    def value_at(price: np.ndarray, at_expiry: bool) -> np.ndarray:
        """Profit of the position for underlying prices `price`, on the nearest expiry or today."""
        total = np.zeros_like(price)
        for leg in legs:
            qty, sign = float(leg["qty"]), _sign(leg)
            if leg["type"] == "FUT":
                total += sign * (price - leg["price"]) * qty
                continue
            remaining = max(leg["_t"] - t0, 0.0) if at_expiry else leg["_t"]
            if remaining <= 0:
                worth = np.maximum(price - leg["strike"], 0.0) if leg["type"] == "CE" else np.maximum(leg["strike"] - price, 0.0)
            else:
                worth = black76.price(price, leg["strike"], remaining, leg["_iv"], leg["type"] == "CE")
            total += sign * (worth - leg["price"]) * qty
        return total

    strikes = sorted({float(l["strike"]) for l in options})
    sd = sigma * math.sqrt(max(t0, 1e-9))
    span = max(2.6 * sd, 0.02)                                   # the graph shows a little beyond two standard deviations
    edges = [s for s in strikes if s > 0]
    if edges:                                                    # and always every strike of the position
        span = max(span, abs(math.log(min(edges) / forward)) * 1.15, abs(math.log(max(edges) / forward)) * 1.15)
    low, high = forward * math.exp(-span), forward * math.exp(span)
    grid = np.unique(np.concatenate([np.linspace(low, high, points), [s for s in strikes if low <= s <= high], [forward, spot]]))
    wide = np.unique(np.concatenate([[1e-6], np.array(strikes), grid, [forward * 4.0]]))
    expiry_wide = value_at(wide, True)

    # unlimited when the profit keeps changing as the price rises without limit (calls and futures)
    slope = sum(_sign(l) * float(l["qty"]) for l in legs if l["type"] in ("CE", "FUT"))
    if any(l["_t"] > t0 + 1e-9 for l in options):            # later expiries: measure the slope numerically
        far = value_at(np.array([forward * 4.0, forward * 4.4]), True)
        slope = float((far[1] - far[0]) / (forward * 0.4))
    max_profit = None if slope > 1e-6 else float(np.max(expiry_wide))
    max_loss = None if slope < -1e-6 else float(np.min(expiry_wide))

    # breakevens: where the expiry profit crosses zero (exact for single-expiry positions, whose profit is piecewise linear)
    breakevens: List[float] = []
    for i in range(len(wide) - 1):
        a, b = expiry_wide[i], expiry_wide[i + 1]
        if a == 0 and (i == 0 or expiry_wide[i - 1] != 0):
            breakevens.append(float(wide[i]))
        elif a * b < 0:
            breakevens.append(float(wide[i] + (wide[i + 1] - wide[i]) * (-a) / (b - a)))
    breakevens = [b for b in breakevens if 1.0 < b < forward * 3.9]

    # probability of profit: lognormal forward at the at-the-money volatility
    pop = None
    if t0 > 0:
        edges = [0.0] + breakevens + [math.inf]
        cdf = lambda x: 0.0 if x <= 0 else 1.0 if math.isinf(x) else float(ndtr((math.log(x / forward) + 0.5 * sd * sd) / sd))
        pop = 0.0
        for lo, hi in zip(edges[:-1], edges[1:]):
            mid = (lo + hi) / 2 if math.isfinite(hi) else (lo * 1.5 if lo > 0 else forward)
            if lo == 0 and math.isfinite(hi):
                mid = hi / 2
            if float(value_at(np.array([mid]), True)[0]) > 0:
                pop += cdf(hi) - cdf(lo)
        pop = round(100.0 * pop, 1)

    premium = sum(-_sign(l) * l["price"] * float(l["qty"]) for l in legs if l["type"] in ("CE", "PE"))
    price_per_lot = sum(-_sign(l) * l["price"] * float(l.get("lots") or 1) for l in options)
    intrinsic = sum(_sign(l) * (max(forward - l["strike"], 0.0) if l["type"] == "CE" else max(l["strike"] - forward, 0.0)) * float(l["qty"]) for l in options)
    time_value = sum(_sign(l) * l["price"] * float(l["qty"]) for l in options) - intrinsic

    day = now.date().isoformat()
    rates = _rates(legs[0].get("underlying", ""), legs[0].get("underlying_type", ""))
    margin_legs = [{"action": l["action"], "type": l["type"], "strike": l["strike"], "qty": float(l["qty"]), "price": l["price"]} for l in legs]
    margin = estimate_margin(legs[0].get("underlying", ""), margin_legs, spot, any(l.get("expiry") == day for l in legs), config=rates)
    # on the expiry day of any leg the exchange adds another 2% exposure on sold index options
    margin_expiry_day = estimate_margin(legs[0].get("underlying", ""), margin_legs, spot, True, config=rates)
    received = sum(l["price"] * float(l["qty"]) for l in options if l["action"] == "SELL")
    funds = margin + received
    pct = lambda v: None if v is None or margin <= 0 else round(100.0 * v / margin, 1)
    risk_reward = round(abs(max_loss) / max_profit, 2) if max_loss is not None and max_profit and max_profit > 0 and max_loss < 0 else None

    return {
        "premium": round(premium, 2), "premium_side": "get" if premium >= 0 else "pay", "price": round(price_per_lot, 2),
        "max_profit": None if max_profit is None else round(max_profit, 2), "max_profit_pct": pct(max_profit),
        "max_loss": None if max_loss is None else round(max_loss, 2), "max_loss_pct": pct(max_loss),
        "breakevens": [{"price": round(b, 2), "pct": round(100.0 * (b / spot - 1.0), 2)} for b in breakevens],
        "risk_reward": risk_reward, "pop": pop, "iv": round(100.0 * sigma, 2), "days": round(t0 * 365.0, 2),
        "intrinsic_value": round(intrinsic, 2), "time_value": round(time_value, 2), "forward": round(forward, 2), "spot": round(spot, 2),
        "margin": round(margin, 2), "funds": round(funds, 2), "expiry": first, "margin_expiry_day": round(margin_expiry_day, 2),
        "chart": {"price": [round(float(x), 2) for x in grid], "expiry": [round(float(v), 2) for v in value_at(grid, True)],
                  "today": [round(float(v), 2) for v in value_at(grid, False)],
                  "sd": {str(k): round(forward * math.exp(k * sd), 2) for k in (-2, -1, 1, 2)}},
        "legs": [{"strike": l["strike"], "type": l["type"], "iv": round(100.0 * l["_iv"], 2)} for l in options],
    }

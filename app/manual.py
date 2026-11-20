"""Ready-made option structures for forward tests started without a saved strategy file.

Each template becomes an ordinary strategy document, so a manual forward test follows exactly the same
rules as a saved strategy: the same entries, stops, targets, delta exits, settlement and costs.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from .strategy_spec import SpecError, parse_strategy

# Each leg is (action, option type, lots, distance factor). The distance factor multiplies the template's
# distance in strikes from ATM: 0 is ATM, 1 is one distance out of the money, -1 one distance in the money.
# "delta" picks the strike by delta instead.
TEMPLATES: Dict[str, Dict[str, Any]] = {
    "short_straddle": {"label": "Short straddle", "legs": [("SELL", "CE", 1, 0), ("SELL", "PE", 1, 0)], "credit": True,
                       "about": "Sell the ATM call and put."},
    "long_straddle": {"label": "Long straddle", "legs": [("BUY", "CE", 1, 0), ("BUY", "PE", 1, 0)], "credit": False,
                      "about": "Buy the ATM call and put."},
    "short_strangle": {"label": "Short strangle", "legs": [("SELL", "CE", 1, 1), ("SELL", "PE", 1, 1)], "credit": True, "distance": 2,
                       "about": "Sell an out-of-the-money call and put."},
    "long_strangle": {"label": "Long strangle", "legs": [("BUY", "CE", 1, 1), ("BUY", "PE", 1, 1)], "credit": False, "distance": 2,
                      "about": "Buy an out-of-the-money call and put."},
    "short_iron_butterfly": {"label": "Short iron butterfly", "credit": True, "distance": 4,
                             "legs": [("BUY", "PE", 1, 1), ("SELL", "PE", 1, 0), ("SELL", "CE", 1, 0), ("BUY", "CE", 1, 1)],
                             "about": "Sell the ATM straddle and buy wings on both sides."},
    "long_iron_butterfly": {"label": "Long iron butterfly", "credit": False, "distance": 4,
                            "legs": [("SELL", "PE", 1, 1), ("BUY", "PE", 1, 0), ("BUY", "CE", 1, 0), ("SELL", "CE", 1, 1)],
                            "about": "Buy the ATM straddle and sell wings on both sides."},
    "long_butterfly": {"label": "Long butterfly (calls)", "credit": False, "distance": 4,
                       "legs": [("BUY", "CE", 1, -1), ("SELL", "CE", 2, 0), ("BUY", "CE", 1, 1)],
                       "about": "Buy one call below ATM, sell two ATM calls, buy one call above ATM."},
    "short_butterfly": {"label": "Short butterfly (calls)", "credit": True, "distance": 4,
                        "legs": [("SELL", "CE", 1, -1), ("BUY", "CE", 2, 0), ("SELL", "CE", 1, 1)],
                        "about": "Sell one call below ATM, buy two ATM calls, sell one call above ATM."},
    "delta_neutral_short": {"label": "Delta neutral short", "credit": True, "delta": 20, "delta_exit_multiple": 2,
                            "legs": [("SELL", "CE", 1, "delta"), ("SELL", "PE", 1, "delta")],
                            "about": "Sell a call and a put with the same delta, and exit a sold leg when its delta grows."},
    "delta_neutral_long": {"label": "Delta neutral long", "credit": False, "delta": 40,
                           "legs": [("BUY", "CE", 1, "delta"), ("BUY", "PE", 1, "delta")],
                           "about": "Buy a call and a put with the same delta."},
}


def describe() -> List[Dict[str, Any]]:
    """Templates and their default settings for the Forward test page."""
    return [{"id": key, "label": item["label"], "about": item["about"], "credit": item["credit"],
             "uses": "delta" if item.get("delta") else "distance" if item.get("distance") else "atm",
             "distance": item.get("distance"), "delta": item.get("delta"), "delta_exit_multiple": item.get("delta_exit_multiple"),
             "legs": [{"action": a, "type": t, "lots": n, "at": f} for a, t, n, f in item["legs"]]}
            for key, item in TEMPLATES.items()]


def _optional(value: Any) -> Optional[float]:
    return None if value is None or value == "" else float(value)


def build(template: str, symbols: Sequence[str], *, name: Optional[str] = None, entry_time: str = "09:20", exit_mode: str = "expiry",
          exit_time: str = "15:30", lots: float = 1, capital: float = 200000, distance: Optional[int] = None, delta: Optional[float] = None,
          entry_dte: Optional[Sequence[int]] = (0,), expiry: str = "current_week", stop_loss: Optional[float] = None,
          target_pct: Optional[float] = None, delta_exit_multiple: Optional[float] = None) -> Dict[str, Any]:
    """A strategy document for one template, checked by the same parser as saved strategies."""
    item = TEMPLATES.get(template)
    if item is None:
        raise SpecError(f"Unknown manual strategy {template!r}")
    if not symbols:
        raise SpecError("Tick at least one instrument")
    if exit_mode not in ("expiry", "intraday"):
        raise SpecError("Exit must be hold to expiry or a time on the same day")
    width = int(item.get("distance") or 0) if distance is None or distance == "" else int(distance)
    if item.get("distance") and width < 1:
        raise SpecError("Distance from ATM must be at least 1 strike")
    size = float(item.get("delta") or 0) if delta is None or delta == "" else float(delta)

    legs = []
    for action, kind, count, at in item["legs"]:
        strike = {"rule": "delta", "delta": size, "tolerance": 5} if at == "delta" else {"rule": "atm_offset", "n": int(at) * width}
        legs.append({"action": action, "type": kind, "lots": count, "strike": strike})

    stop = {"mode": "none"}
    if _optional(stop_loss):
        stop = {"mode": "points", "amount": float(stop_loss)}
    target = {"mode": "none"}
    if _optional(target_pct):
        if not item["credit"]:
            raise SpecError("A target as a share of credit needs a strategy that receives premium")
        target = {"mode": "credit_pct", "pct": float(target_pct) / 100.0}
    exit_multiple = item.get("delta_exit_multiple") if delta_exit_multiple is None or delta_exit_multiple == "" else _optional(delta_exit_multiple)
    any_sell = any(leg[0] == "SELL" for leg in item["legs"])

    main = symbols[0]
    document = {
        "format": "bt-strategy-config", "version": 1,
        "strategy": {
            "name": (name or "").strip() or item["label"], "underlying": main, "data_source": main.lower(), "tags": ["manual", template],
            "extra_symbols": [{"data_source": symbol.lower()} for symbol in symbols[1:]],
            "capital": _optional(capital), "lots_per_entry": float(lots), "multi_symbol": "portfolio",
            "expiry": {"which": expiry}, "entry_days": {"dte": [int(x) for x in (entry_dte or [])]},
            "schedule": [{"start": entry_time, "end": entry_time, "every_min": 1}],
            "legs": {"preset": "custom", "list": legs},
            "stop": stop, "target": target,
            "delta_exit": {"mode": "multiple", "multiple": exit_multiple} if exit_multiple and any_sell else {"mode": "none"},
            "exit": {"hold": "to_expiry"} if exit_mode == "expiry" else {"intraday_at": exit_time},
            "daily_limit": {"max_loss_pct": None}, "fill_buffer_min": 5, "risk_free_pct": 6,
            "costs": {"slippage_pct": 0, "slippage_min_points": 0, "brokerage_per_order": 0},
        },
    }
    parse_strategy(document)
    return document

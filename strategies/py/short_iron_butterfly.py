#!/usr/bin/env python3
"""Short Iron Butterfly on NIFTY weekly options.

    B  ATM - width  PE   (hedge)
    S  ATM          PE
    S  ATM          CE
    B  ATM + width  CE   (hedge)

ATM is the NIFTY spot rounded to the nearest strike. The position opens at the first trading day
on or after `entry_dte` calendar days before expiry and is held to expiry. It settles at the market close\nunless `exit_time` sets an earlier time on expiry day.

Run directly:
    python strategies/py/short_iron_butterfly.py --selftest
    python strategies/py/short_iron_butterfly.py --write-json
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Optional

NAME = "Short Iron Butterfly"
PARAMETERS = {
    "wing_width": 200, "lots": 1, "entry_dte": 6, "entry_time": "09:20", "exit_time": None,
    "target_pct": None, "sl_pct": None, "slippage_points": 0.0, "capital": 200000.0,
}


def build_strategy(wing_width: int = 200, lots: int = 1, entry_dte: int = 6, entry_time: str = "09:20", exit_time: Optional[str] = None,
                   target_pct: Optional[float] = None, sl_pct: Optional[float] = None, slippage_points: float = 0.0,
                   capital: float = 200000.0) -> dict:
    """Return the strategy in the engine's JSON format."""
    if wing_width <= 0:
        raise ValueError("wing_width must be positive")

    def leg(action: str, kind: str, points: int) -> dict:
        return {"action": action, "type": kind, "lots": lots, "strike": {"rule": "atm_points", "points": points}}

    return {
        "name": NAME, "underlying": "NIFTY", "data_source": "nifty", "tags": ["iron_butterfly"], "capital": capital,
        "expiry": {"which": "current_week"}, "entry_days": {"calendar_days_before_expiry": entry_dte},
        "atm_source": "spot", "schedule": [{"start": entry_time, "end": entry_time, "every_min": 1}],
        "legs": {"preset": "custom", "list": [leg("BUY", "PE", wing_width), leg("SELL", "PE", 0), leg("SELL", "CE", 0), leg("BUY", "CE", wing_width)]},
        "stop": {"mode": "credit_pct", "pct": sl_pct} if sl_pct else {"mode": "none"},
        "target": {"mode": "credit_pct", "pct": target_pct} if target_pct else {"mode": "none"},
        "exit": {"hold": "to_expiry", **({"settle_at": exit_time} if exit_time else {})}, "daily_limit": {"max_loss_pct": None},
        "costs": {"slippage_pct": 0.0, "slippage_min_points": slippage_points, "brokerage_per_order": 0.0},
        "fill_buffer_min": 5, "lots_per_entry": 1, "risk_free_pct": 6.0,
    }


def round_to_step(price: float, step: int) -> int:
    return int(math.floor(price / step + 0.5)) * step


def payoff_summary(atm: int, width: int, credit_points: float, lot_size: int) -> dict:
    """Closed-form values of the position at expiry."""
    return {"max_profit": credit_points * lot_size, "max_loss": (credit_points - width) * lot_size,
            "breakevens": (atm - credit_points, atm + credit_points)}


def selftest() -> None:
    atm = round_to_step(25418.05, 50)
    assert atm == 25400
    credit = -92.80 + 170.05 + 197.45 - 112.05
    result = payoff_summary(atm, 200, credit, 65)
    assert abs(credit - 162.65) < 1e-9
    assert round(result["max_profit"]) == 10572 and round(result["max_loss"]) == -2428
    assert abs(result["breakevens"][0] - 25237.35) < 1e-6 and abs(result["breakevens"][1] - 25562.65) < 1e-6
    assert round_to_step(25424.9, 50) == 25400 and round_to_step(25425.0, 50) == 25450
    print("SELFTEST OK")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=NAME)
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--write-json", action="store_true")
    args = parser.parse_args()
    if args.selftest:
        selftest()
    if args.write_json:
        target = Path(__file__).resolve().parents[1] / "json" / "short_iron_butterfly.strategy.json"
        target.write_text(json.dumps({"format": "bt-strategy-config", "version": 1, "strategy": build_strategy()}, indent=2), encoding="utf-8")
        print(f"Wrote {target}")

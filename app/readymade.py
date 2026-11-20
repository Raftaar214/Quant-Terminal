"""Ready-made option strategies for the leg builder, grouped as Bullish, Bearish, Neutral and Others.

Each leg is (action, option type, lots, width factor, hedge factor). Its strike is
    ATM + width factor x width / 2 + hedge factor x hedge + shift x strike step
snapped to the nearest listed strike. Width is the distance between the two inner strikes (a 400 point short
strangle sells ATM - 200 and ATM + 200). Hedge is how far the bought wings sit beyond them. With NIFTY's
defaults (width 400, hedge 200) this gives the same legs as Sensibull's ready-made strategies.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from . import instrument_file
from .strategy_spec import SpecError

CATEGORIES = ["Bullish", "Bearish", "Neutral", "Others"]
B, S = "BUY", "SELL"
TEMPLATES: Dict[str, Dict[str, Any]] = {
    # Bullish
    "buy_call": {"label": "Buy Call", "category": "Bullish", "legs": [(B, "CE", 1, 0, 0)]},
    "sell_put": {"label": "Sell Put", "category": "Bullish", "legs": [(S, "PE", 1, 0, 0)]},
    "bull_call_spread": {"label": "Bull Call Spread", "category": "Bullish", "legs": [(B, "CE", 1, 0, 0), (S, "CE", 1, 0, 1)]},
    "bull_put_spread": {"label": "Bull Put Spread", "category": "Bullish", "legs": [(B, "PE", 1, 0, -1), (S, "PE", 1, 0, 0)]},
    "call_ratio_back_spread": {"label": "Call Ratio Back Spread", "category": "Bullish", "legs": [(S, "CE", 1, 0, 0), (B, "CE", 2, 0, 1)]},
    "long_synthetic": {"label": "Long Synthetic", "category": "Bullish", "legs": [(S, "PE", 1, 0, 0), (B, "CE", 1, 0, 0)]},
    "range_forward": {"label": "Range Forward", "category": "Bullish", "legs": [(S, "PE", 1, -1, 0), (B, "CE", 1, 1, 0)]},
    "bullish_butterfly": {"label": "Bullish Butterfly", "category": "Bullish", "legs": [(B, "CE", 1, 0, 0), (S, "CE", 2, 0, 1), (B, "CE", 1, 0, 2)]},
    "bullish_condor": {"label": "Bullish Condor", "category": "Bullish", "legs": [(B, "CE", 1, 0, 0), (S, "CE", 1, 0, 1), (S, "CE", 1, 0, 2), (B, "CE", 1, 0, 3)]},
    # Bearish
    "buy_put": {"label": "Buy Put", "category": "Bearish", "legs": [(B, "PE", 1, 0, 0)]},
    "sell_call": {"label": "Sell Call", "category": "Bearish", "legs": [(S, "CE", 1, 0, 0)]},
    "bear_call_spread": {"label": "Bear Call Spread", "category": "Bearish", "legs": [(S, "CE", 1, 0, 0), (B, "CE", 1, 0, 1)]},
    "bear_put_spread": {"label": "Bear Put Spread", "category": "Bearish", "legs": [(S, "PE", 1, 0, -1), (B, "PE", 1, 0, 0)]},
    "put_ratio_back_spread": {"label": "Put Ratio Back Spread", "category": "Bearish", "legs": [(B, "PE", 2, 0, -1), (S, "PE", 1, 0, 0)]},
    "short_synthetic": {"label": "Short Synthetic", "category": "Bearish", "legs": [(B, "PE", 1, 0, 0), (S, "CE", 1, 0, 0)]},
    "risk_reversal": {"label": "Risk Reversal", "category": "Bearish", "legs": [(B, "PE", 1, -1, 0), (S, "CE", 1, 1, 0)]},
    "bearish_butterfly": {"label": "Bearish Butterfly", "category": "Bearish", "legs": [(B, "PE", 1, 0, -2), (S, "PE", 2, 0, -1), (B, "PE", 1, 0, 0)]},
    "bearish_condor": {"label": "Bearish Condor", "category": "Bearish", "legs": [(B, "PE", 1, 0, -3), (S, "PE", 1, 0, -2), (S, "PE", 1, 0, -1), (B, "PE", 1, 0, 0)]},
    # Neutral
    "short_straddle": {"label": "Short Straddle", "category": "Neutral", "legs": [(S, "PE", 1, 0, 0), (S, "CE", 1, 0, 0)]},
    "short_iron_butterfly": {"label": "Short Iron Butterfly", "category": "Neutral", "legs": [(B, "PE", 1, 0, -1), (S, "PE", 1, 0, 0), (S, "CE", 1, 0, 0), (B, "CE", 1, 0, 1)]},
    "short_strangle": {"label": "Short Strangle", "category": "Neutral", "legs": [(S, "PE", 1, -1, 0), (S, "CE", 1, 1, 0)]},
    "short_iron_condor": {"label": "Short Iron Condor", "category": "Neutral", "legs": [(B, "PE", 1, -1, -1), (S, "PE", 1, -1, 0), (S, "CE", 1, 1, 0), (B, "CE", 1, 1, 1)]},
    "call_ratio_spread": {"label": "Call Ratio Spread", "category": "Neutral", "legs": [(B, "CE", 1, 0, 0), (S, "CE", 2, 0, 1)]},
    "put_ratio_spread": {"label": "Put Ratio Spread", "category": "Neutral", "legs": [(S, "PE", 2, 0, -1), (B, "PE", 1, 0, 0)]},
    "jade_lizard": {"label": "Jade Lizard", "category": "Neutral", "legs": [(S, "PE", 1, -1, 0), (S, "CE", 1, 1, 0), (B, "CE", 1, 1, 1)]},
    "reverse_jade_lizard": {"label": "Reverse Jade Lizard", "category": "Neutral", "legs": [(B, "PE", 1, -1, -1), (S, "PE", 1, -1, 0), (S, "CE", 1, 1, 0)]},
    # Others
    "long_straddle": {"label": "Long Straddle", "category": "Others", "legs": [(B, "PE", 1, 0, 0), (B, "CE", 1, 0, 0)]},
    "long_iron_butterfly": {"label": "Long Iron Butterfly", "category": "Others", "legs": [(B, "PE", 1, 0, 0), (S, "PE", 1, 0, -1), (S, "CE", 1, 0, 1), (B, "CE", 1, 0, 0)]},
    "long_strangle": {"label": "Long Strangle", "category": "Others", "legs": [(B, "PE", 1, -1, 0), (B, "CE", 1, 1, 0)]},
    "long_iron_condor": {"label": "Long Iron Condor", "category": "Others", "legs": [(B, "PE", 1, -1, 0), (S, "PE", 1, -1, -1), (S, "CE", 1, 1, 1), (B, "CE", 1, 1, 0)]},
    "strip": {"label": "Strip", "category": "Others", "legs": [(B, "PE", 2, 0, 0), (B, "CE", 1, 0, 0)]},
    "strap": {"label": "Strap", "category": "Others", "legs": [(B, "PE", 1, 0, 0), (B, "CE", 2, 0, 0)]},
}


def describe() -> List[Dict[str, Any]]:
    return [{"id": key, "label": item["label"], "category": item["category"], "uses_width": any(l[3] for l in item["legs"]),
             "uses_hedge": any(l[4] for l in item["legs"]),
             "legs": [{"action": a, "type": t, "lots": n, "width": w, "hedge": h} for a, t, n, w, h in item["legs"]]} for key, item in TEMPLATES.items()]


def strike_step(strikes: Sequence[float], spot: float) -> float:
    """Spacing of the listed strikes around the current price."""
    near = sorted(s for s in strikes if abs(s - spot) <= 0.03 * spot) or sorted(strikes)
    gaps = [b - a for a, b in zip(near, near[1:]) if b > a]
    return float(min(gaps)) if gaps else 1.0


def build(template: str, segment: str, underlying: str, expiry: str, spot: float, *, width: Optional[float] = None, hedge: Optional[float] = None,
          shift: int = 0, multiplier: int = 1, broker: str = "upstox") -> Dict[str, Any]:
    """The legs a ready-made strategy places on one underlying and expiry, at the strikes listed nearest its rule."""
    item = TEMPLATES.get(template)
    if item is None:
        raise SpecError(f"Unknown ready-made strategy {template!r}")
    if not spot or spot <= 0:
        raise SpecError(f"The {underlying} price has not arrived yet, so the ATM strike is not known")
    if int(multiplier) < 1:
        raise SpecError("Multiplier must be at least 1")
    chains = {kind: instrument_file.contracts(segment, underlying, kind, expiry, broker=broker) for kind in {l[1] for l in item["legs"]}}
    expiry = next(iter(chains.values()))["expiry"]
    for kind, chain in chains.items():
        if chain["expiry"] != expiry:
            chains[kind] = instrument_file.contracts(segment, underlying, kind, expiry, broker=broker)
    strikes = sorted({r["strike"] for chain in chains.values() for r in chain["rows"]})
    step = strike_step(strikes, spot)
    atm = min(strikes, key=lambda s: (abs(s - spot), s))
    width = float(width) if width is not None else 8 * step
    hedge = float(hedge) if hedge is not None else 4 * step
    if width < 0 or hedge < 0:
        raise SpecError("Width and hedge must not be negative")
    legs = []
    for action, kind, lots, w, h in item["legs"]:
        rows = chains[kind]["rows"]
        target = atm + w * width / 2.0 + h * hedge + int(shift) * step
        row = min(rows, key=lambda r: (abs(r["strike"] - target), r["strike"]))
        legs.append({"key": row["key"], "action": action, "type": kind, "strike": row["strike"], "lots": lots * int(multiplier), "row": row})
    return {"template": template, "label": item["label"], "expiry": expiry, "atm": atm, "step": step, "width": width, "hedge": hedge,
            "uses_width": any(l[3] for l in item["legs"]), "uses_hedge": any(l[4] for l in item["legs"]), "legs": legs}

"""Mother candle inside-bar breakout: the setup rules, shared by the live paper algo and its backtest.

A mother candle is followed by at least two candles that close inside its high and low. The candle that then closes outside,
on the third candle after the mother or later up to `break_by`, is the breakout candle. The trade is taken only when a later
candle breaks the breakout candle's high (buy) or low (sell). Only finished candles are used.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
FIRST_BREAK = 3              # the mother candle, two candles inside it, then the breakout candle at the earliest


def minute_of(label: str) -> int:
    return int(label[:2]) * 60 + int(label[3:5])


def label_of(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def bars_of(candles: List[dict], minutes: int, start: int, now: int) -> List[dict]:
    """Candles of `minutes` length, counted from minute-of-day `start`, that were finished by minute-of-day `now`. A candle
    is finished by the clock, so one with no tick in its last minute is not held back. n = one-minute candles inside it."""
    out: List[dict] = []
    for c in candles:
        at = minute_of(c["t"])
        if at < start:
            continue
        bucket = start + (at - start) // minutes * minutes
        if bucket + minutes > now:
            continue
        if out and out[-1]["m"] == bucket:
            bar = out[-1]
            bar.update(h=max(bar["h"], c["h"]), l=min(bar["l"], c["l"]), c=c["c"], n=bar["n"] + 1)
        else:
            out.append({"m": bucket, "t": label_of(bucket), "o": c["o"], "h": c["h"], "l": c["l"], "c": c["c"], "n": 1})
    return out


def find_setup(bars: List[dict], at: int, p: Dict[str, Any], earlier: List[float]) -> Optional[Dict[str, Any]]:
    """The setup whose breakout candle is bars[at], or None. `earlier` are the ranges of the candles of earlier days, oldest
    first. ok is False when the breakout candle is too weak for the size filters."""
    size = int(p["candle_min"])
    least = max(1, size // 2)
    k = bars[at]
    for number in range(FIRST_BREAK, min(int(p["break_by"]), at) + 1):
        group = bars[at - number:at + 1]
        mother = group[0]
        if any(b["m"] != mother["m"] + j * size or b["n"] < least for j, b in enumerate(group)):
            continue                                     # a candle of the pattern is missing or was seen only in part
        inside = group[1:-1]
        high, low = mother["h"], mother["l"]
        if not all(low < b["c"] < high for b in inside):
            continue
        if p["inside_mode"] == "full" and not all(b["h"] <= high and b["l"] >= low for b in inside):
            continue
        side = "CE" if k["c"] > high else "PE" if k["c"] < low else None
        if side is None or k["h"] <= k["l"] or p["sides"] not in ("both", side):
            continue
        d = 1 if side == "CE" else -1
        if p["same_colour"] and (mother["c"] - mother["o"]) * d <= 0:
            continue
        span = k["h"] - k["l"]
        checks = []
        pct = 100.0 * span / k["c"]
        if p["min_break_pct"]:
            checks.append({"name": f"Breakout candle ≥ {p['min_break_pct']:g}% of price", "ok": bool(pct >= p["min_break_pct"]), "value": f"{pct:.3f}%"})
        if p.get("min_close_pct"):
            beyond = 100.0 * (k["c"] - (high if d > 0 else low)) * d / k["c"]
            checks.append({"name": f"Closes ≥ {p['min_close_pct']:g}% beyond the mother", "ok": bool(beyond >= p["min_close_pct"]), "value": f"{beyond:.3f}%"})
        ranges = (list(earlier) + [b["h"] - b["l"] for b in bars[:at]])[-int(p["atr_candles"]):]
        average = sum(ranges) / len(ranges) if len(ranges) >= int(p["atr_candles"]) else None
        ratio = span / average if average else None
        if p["min_break_atr"]:
            checks.append({"name": f"Breakout candle ≥ {p['min_break_atr']:g}× the average of {int(p['atr_candles'])} candles",
                           "ok": bool(ratio is not None and ratio >= p["min_break_atr"]), "value": f"{ratio:.2f}×" if ratio is not None else "average not known yet"})
        level, opposite = (k["h"], k["l"]) if d > 0 else (k["l"], k["h"])
        return {"t": k["t"], "m": k["m"], "side": side, "number": number, "mother_t": mother["t"], "mother_high": high, "mother_low": low,
                "level": level, "opposite": opposite, "stop": (k["h"] + k["l"]) / 2 if p["stop_basis"] == "half" else opposite,
                "close": k["c"], "span_pct": round(pct, 3), "atr_x": ratio, "checks": checks,
                "until": k["m"] + size * (1 + int(p["entry_valid"])), "ok": all(c["ok"] for c in checks)}
    return None


def day_bars(rows: List[Any], minutes: int, start: int, end: int) -> List[dict]:
    """Finished candles of every day in broker rows [timestamp, open, high, low, close, ...], oldest first."""
    days: Dict[str, Dict[str, dict]] = {}
    for row in rows or []:
        try:
            stamp = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
            o, h, l, c = (float(x) for x in row[1:5])
        except (TypeError, ValueError, IndexError):
            continue
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone(IST)
        label = stamp.strftime("%H:%M")
        if not (o > 0 and l > 0 and c > 0 and h >= l) or not start <= minute_of(label) <= end:
            continue
        days.setdefault(stamp.date().isoformat(), {})[label] = {"t": label, "o": o, "h": h, "l": l, "c": c}
    out: List[dict] = []
    for day in sorted(days):
        out += bars_of([days[day][t] for t in sorted(days[day])], minutes, start, 24 * 60 + minutes)
    return out


def ema_series(closes: List[float], span: int, seed: Optional[float] = None) -> List[float]:
    out, value, alpha = [], seed, 2.0 / (span + 1)
    for close in closes:
        value = close if value is None else value + alpha * (close - value)
        out.append(value)
    return out


def ema_crossed_back(bars: List[dict], averages: List[float], entry_minute: int, size: int, d: int) -> Optional[int]:
    """Index of the first bar, from the one the trade was entered in, that closes on the wrong side of the average after one
    has closed on the right side. None while the trade stays on."""
    right = False
    for i, bar in enumerate(bars):
        if bar["m"] + size <= entry_minute:
            continue
        side = (bar["c"] - averages[i]) * d
        if side > 0:
            right = True
        elif right:
            return i
    return None

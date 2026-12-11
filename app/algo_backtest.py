"""Fast backtests of the algo strategies on one-minute history.

Data: Upstox one-minute candles of the spot index, the current-month future (for volume) and the weekly option chain,
including expired weekly contracts. Each instrument is downloaded once and cached under the cache folder, so a rerun
with other parameters takes seconds.

Each day is computed with array operations: VWAP, EMAs, the rolling breakout levels, the opening range, the breakout
candles, the retest and bounce searches, the strike scan and the exits are NumPy expressions over the day's minutes.
Python only steps through the few events of a day (signals and exits), never through every minute.

The rules are the live algo's (app/algos.py) with the same parameters. What one-minute candles cannot show is in
LIMITS and comes back with every result.
"""
from __future__ import annotations

import math
import re
import time
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import algos, black76, instrument_file, mother
from .analytics import years_to
from .brokers.base import BrokerError
from .config import cache_dir
from .legs import session_end, session_start

LIMITS = [
    "Prices are one-minute candles: bid and ask are not in the history, so every buy pays the candle price plus half the assumed spread and every sell gets it minus half.",
    "Inside one minute the order of high and low is unknown: when a stop and a target fall in the same minute, the stop is taken (pessimistic).",
    "Scalper entries happen inside the breakout minute; the option price there is estimated from how far the future had moved through its range.",
    "The profit lock can sell only from the minute after its trigger, at its price or at a lower opening price.",
    "Underlying stops and targets exit at the option's close of the minute they are hit.",
    "Mother candle entries happen inside a minute: the option is bought at that minute's close, or at its open when the minute opens beyond the level.",
    "Spread and ask-quantity filters use the assumed spread, not the real order book.",
]


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name)[:150]


def to_frame(rows) -> pd.DataFrame:
    """Upstox candle rows [timestamp, o, h, l, c, volume, oi] to a frame indexed by IST minute, oldest first."""
    if not rows:
        return pd.DataFrame(columns=["o", "h", "l", "c", "v", "oi"], dtype=float)
    frame = pd.DataFrame([r[:7] + [0.0] * (7 - len(r[:7])) for r in rows], columns=["ts", "o", "h", "l", "c", "v", "oi"])
    stamps = pd.to_datetime(frame.pop("ts"), utc=True).dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    frame.index = stamps.values
    frame = frame.astype(float)
    return frame[~frame.index.duplicated(keep="last")].sort_index()


# ---------------------------------------------------------------------------------------------------------- data
class History:
    """One-minute history of one underlying from Upstox, cached on disk."""

    def __init__(self, broker, broker_name: str, segment: str, underlying: str, log: Callable[[str], None] = lambda text: None, pause: float = 0.12):
        self.broker, self.broker_name, self.segment, self.underlying = broker, broker_name, segment, underlying.upper()
        self.log, self.pause, self.calls = log, pause, 0
        self.dir = cache_dir() / "history"
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            active = instrument_file.contracts(segment, self.underlying, "CE", "", broker=broker_name)
            self.active_expiries = list(active["expiries"])
            self.spot_key = active["underlying_key"]
        except instrument_file.InstrumentFileError as exc:
            raise BrokerError(str(exc)) from None
        self._expired: Optional[List[str]] = None

    def _call(self, fn, *args):
        # Upstox allows about 2,000 history requests per 30 minutes: when it refuses, wait longer each time (up to ~30 minutes in all)
        waits = (30, 60, 90, 120, 180, 240, 300, 300, 300, 300)
        for attempt in range(len(waits) + 1):
            time.sleep(self.pause)
            self.calls += 1
            try:
                return fn(*args)
            except BrokerError as exc:
                text = str(exc).lower()
                if attempt == len(waits) or not any(word in text for word in ("429", "too many", "rate limit", "unreachable", "could not be reached")):
                    raise
                self.log(f"Upstox asked to slow down ({exc}); waiting {waits[attempt]} s")
                time.sleep(waits[attempt])

    def _json(self, name: str, fetch, keep: bool = True):
        import json
        path = self.dir / f"{_safe(name)}.json"
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        value = fetch()
        if keep:
            path.write_text(json.dumps(value), encoding="utf-8")
        return value

    def candles(self, key: str, start: str, end: str, expired: bool) -> pd.DataFrame:
        today = date.today().isoformat()
        path = self.dir / f"{_safe(f'{key}_{start}_{end}')}.parquet"
        if path.exists():
            return pd.read_parquet(path)
        parts, cursor = [], datetime.fromisoformat(start).date()
        last = datetime.fromisoformat(end).date()
        while cursor <= last:                                  # one-minute history comes in pieces of up to a month
            piece_end = min(last, cursor + timedelta(days=27))
            fetch = self.broker.expired_candles if expired else self.broker.historical_candles
            parts.append(to_frame(self._call(fetch, key, cursor.isoformat(), piece_end.isoformat())))
            cursor = piece_end + timedelta(days=1)
        frame = pd.concat(parts).sort_index() if parts else to_frame([])
        frame = frame[~frame.index.duplicated(keep="last")]
        if end < today:                                        # a day still trading is fetched again next time
            frame.to_parquet(path)
        return frame

    def expiries(self) -> List[str]:
        if self._expired is None:
            self._expired = self._json(f"expired_expiries_{self.spot_key}_{date.today().isoformat()}",
                                       lambda: self._call(self.broker.expired_expiries, self.spot_key))
        return sorted(set(self._expired) | set(self.active_expiries))

    def chain(self, expiry: str) -> Dict[str, Any]:
        if expiry in self.active_expiries:
            rows = []
            for kind in ("CE", "PE"):
                rows += instrument_file.contracts(self.segment, self.underlying, kind, expiry, broker=self.broker_name)["rows"]
            keys = {(float(r["strike"]), r["type"]): r["key"] for r in rows}
            units = float(rows[0]["units_per_lot"]) if rows else 1.0
            expired = False
        else:
            items = self._json(f"expired_options_{self.spot_key}_{expiry}", lambda: self._call(self.broker.expired_contracts, "option", self.spot_key, expiry))
            keys = {(float(i["strike_price"]), i["instrument_type"]): i["instrument_key"] for i in items if i.get("instrument_type") in ("CE", "PE")}
            units = float(next((i.get("lot_size") for i in items if i.get("lot_size")), 1.0)) * float(next((i.get("qty_multiplier") or 1 for i in items), 1))
            expired = True
        strikes = sorted({k for k, _ in keys})
        return {"expiry": expiry, "keys": keys, "strikes": strikes, "units": units, "expired": expired}

    def future_for(self, day: str) -> Tuple[Optional[str], bool]:
        """The current-month future on `day`: (key, expired)."""
        found: List[Tuple[str, str, bool]] = []
        try:
            for row in instrument_file.contracts(self.segment, self.underlying, "FUT", "", broker=self.broker_name)["rows"]:
                if row["expiry"] >= day:
                    found.append((row["expiry"], row["key"], False))
        except instrument_file.InstrumentFileError:
            pass
        for expiry in [e for e in self.expiries() if e >= day and e not in self.active_expiries][:8]:
            items = self._json(f"expired_futures_{self.spot_key}_{expiry}", lambda e=expiry: self._call(self.broker.expired_contracts, "future", self.spot_key, e))
            if items:
                found.append((expiry, items[0]["instrument_key"], True))
                break
        if not found:
            return None, False
        _, key, expired = min(found)
        return key, expired

    def load(self, start: str, end: str, expiry_rule: str, each_side: int) -> List[Dict[str, Any]]:
        """Every trading day from start to end with its spot, future volume and option chain, aligned on the day's minutes."""
        spot = self.candles(self.spot_key, start, end, expired=False)
        if spot.empty:
            return []
        expiries = self.expiries()
        days = sorted({d.isoformat() for d in spot.index.date})
        plan: Dict[str, str] = {}
        for day in days:
            later = [e for e in expiries if e >= day]
            if not later:
                continue
            at = 1 if expiry_rule == "next" or (expiry_rule == "nearest_roll" and later[0] == day) else 0
            plan[day] = later[min(at, len(later) - 1)]
        dte = _dte_map(days, expiries)
        out = []
        chains: Dict[str, Dict[str, Any]] = {}
        futures: Dict[str, Tuple[Optional[str], bool]] = {day: self.future_for(day) for day in plan}
        fut_frames: Dict[str, pd.DataFrame] = {}
        for key in {k for k, _ in futures.values() if k}:
            used = [d for d, (k, _) in futures.items() if k == key]
            expired = next(e for k, e in futures.values() if k == key)
            fut_frames[key] = self.candles(key, min(used), max(used), expired)
        option_frames: Dict[str, pd.DataFrame] = {}
        for expiry in sorted(set(plan.values())):
            chain = chains[expiry] = self.chain(expiry)
            used = [d for d in plan if plan[d] == expiry]
            if not chain["strikes"] or not used:
                continue
            window = spot[(spot.index >= pd.Timestamp(min(used))) & (spot.index < pd.Timestamp(max(used)) + pd.Timedelta(days=1))]
            step = _step(chain["strikes"], float(window["c"].iloc[-1]))
            low, high = window["l"].min() - (each_side + 3) * step, window["h"].max() + (each_side + 3) * step
            wanted = [k for k in chain["strikes"] if low <= k <= high]
            self.log(f"Expiry {expiry}: {len(wanted)} strikes x 2 for {len(used)} day(s)")
            for strike in wanted:
                for kind in ("CE", "PE"):
                    key = chain["keys"].get((strike, kind))
                    if key and key not in option_frames:
                        option_frames[key] = self.candles(key, min(used), min(max(used), expiry), chain["expired"])
        for day in days:
            if day not in plan:
                continue
            index = spot.index[(spot.index >= pd.Timestamp(day)) & (spot.index < pd.Timestamp(day) + pd.Timedelta(days=1))]
            if len(index) < 30:
                continue
            chain = chains[plan[day]]
            day_spot = spot.loc[index]
            fkey = futures[day][0]
            fut = fut_frames.get(fkey, to_frame([])).reindex(index) if fkey else pd.DataFrame(index=index, columns=["o", "h", "l", "c", "v", "oi"], dtype=float)
            options = {}
            for (strike, kind), key in chain["keys"].items():
                frame = option_frames.get(key)
                if frame is None:
                    continue
                aligned = frame.reindex(index)
                if aligned["c"].notna().sum() == 0:
                    continue
                close = aligned["c"].ffill()
                options[(strike, kind)] = {"o": aligned["o"].fillna(close).to_numpy(), "h": aligned["h"].fillna(close).to_numpy(), "l": aligned["l"].fillna(close).to_numpy(),
                                           "c": close.to_numpy(), "v": aligned["v"].fillna(0.0).to_numpy(), "oi": aligned["oi"].ffill().to_numpy(), "key": key}
            strikes = sorted({k for k, _ in options})
            out.append({"day": day, "expiry": plan[day], "nearest": dte[day][0], "dte": dte[day][1], "t": np.array([x.strftime("%H:%M") for x in index]), "m": np.array([x.hour * 60 + x.minute for x in index]),
                        "so": day_spot["o"].to_numpy(), "sh": day_spot["h"].to_numpy(), "sl": day_spot["l"].to_numpy(), "sc": day_spot["c"].to_numpy(),
                        "fo": fut["o"].ffill().to_numpy(), "fh": fut["h"].ffill().to_numpy(), "fl": fut["l"].ffill().to_numpy(), "fc": fut["c"].ffill().to_numpy(),
                        "fv": fut["v"].fillna(0.0).to_numpy(), "options": options, "strikes": strikes, "units": chain["units"],
                        "step": _step(strikes, float(day_spot["c"].iloc[0])) if strikes else 50.0})
        return out


def _step(strikes: List[float], near: float) -> float:
    close = sorted(strikes, key=lambda k: abs(k - near))[:12]
    diffs = np.diff(sorted(close))
    diffs = diffs[diffs > 0]
    return float(np.median(diffs)) if len(diffs) else 50.0


def _minutes(label: str) -> int:
    return int(label[:2]) * 60 + int(label[3:])


def _vwap(h, l, c, v):
    typical = (h + l + c) / 3.0
    cum_v = np.cumsum(v)
    twap = np.cumsum(c) / np.arange(1, len(c) + 1)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(cum_v > 0, np.cumsum(typical * v) / np.where(cum_v > 0, cum_v, 1), twap)


def _first(mask: np.ndarray, start: int = 0) -> int:
    """Index of the first True at or after start, or -1."""
    if start >= len(mask):
        return -1
    hit = np.flatnonzero(mask[start:])
    return int(hit[0]) + start if len(hit) else -1


def _trade(day: Dict[str, Any], p: Dict[str, Any], side: str, strike: float, lots: int, entry_i: int, entry: float, exit_i: int, exit_: float,
           reason: str, extra: Dict[str, Any]) -> Dict[str, Any]:
    qty = lots * day["units"]
    costs = algos.side_charges(entry, qty, True, p) + algos.side_charges(exit_, qty, False, p)
    gross = (exit_ - entry) * qty
    return {"date": day["day"], "expiry": day["expiry"], "side": side, "strike": strike, "label": f"{int(strike)} {side}", "lots": lots, "qty": qty,
            "entry_time": day["t"][entry_i], "entry": round(entry, 2), "exit_time": day["t"][exit_i], "exit": round(exit_, 2), "reason": reason,
            "gross": round(gross, 2), "costs": round(costs, 2), "net": round(gross - costs, 2), **extra}


# ---------------------------------------------------------------------------------------------------------- ORB
def orb_day(day: Dict[str, Any], p: Dict[str, Any], spread: float) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    t, m = day["t"], day["m"]
    sh, sl, sc, so = day["sh"], day["sl"], day["sc"], day["so"]
    fv = day["fv"]
    start = p["range_start"] or session_start("NSE_FO" if not day.get("segment") else day["segment"])
    end_m = _minutes(start) + int(p["range_minutes"])
    in_range = (m >= _minutes(start)) & (m < end_m)
    note: Dict[str, Any] = {"date": day["day"]}
    if p["range_high"] is not None:
        high, low = float(p["range_high"]), float(p["range_low"])
    elif in_range.any():
        high, low = float(sh[in_range].max()), float(sl[in_range].min())
    else:
        note["skip"] = "no opening range"
        return [], note
    width = high - low
    pct = 100.0 * width / ((high + low) / 2)
    note.update(high=high, low=low, width=round(width, 2))
    if width <= 0 or pct < p["min_range_pct"] or pct > p["max_range_pct"]:
        note["skip"] = f"range {pct:.2f}% outside {p['min_range_pct']}-{p['max_range_pct']}%"
        return [], note
    vwap = _vwap(sh, sl, sc, fv)
    range_vol = fv[in_range].sum() / max(1, in_range.sum())
    n = int(p["confirm_candle_min"])
    after = np.flatnonzero(m >= end_m)
    if not len(after):
        return [], note
    buckets = (m[after] - end_m) // n
    starts = np.r_[0, np.flatnonzero(np.diff(buckets)) + 1]
    ends = np.r_[starts[1:] - 1, len(after) - 1]
    b_first, b_last = after[starts], after[ends]
    complete = (m[b_last] == end_m + buckets[starts] * n + n - 1)
    b_open, b_close = so[b_first], sc[b_last]
    b_high = np.maximum.reduceat(sh[after], starts)
    b_low = np.minimum.reduceat(sl[after], starts)
    b_vol = np.add.reduceat(fv[after], starts)
    b_count = ends - starts + 1
    buf, fail, zone = p["break_buffer_pct"] / 100 * width, p["fail_close_pct"] / 100 * width, p["retest_zone_pct"] / 100 * width
    # volume baseline of each breakout candle: the 20 minutes before it (or the opening range)
    cum = np.r_[0.0, np.cumsum(fv)]
    cnt = np.r_[0, np.cumsum(fv > 0)]
    lo_idx = np.maximum(b_first - 20, 0)
    recent = (cum[b_first] - cum[lo_idx]) / np.maximum(cnt[b_first] - cnt[lo_idx], 1)
    base = np.where((p.get("volume_baseline", "recent") == "recent") & (cnt[b_first] - cnt[lo_idx] > 0), recent, range_vol)
    timeout = int(p["retest_timeout_min"])
    span = int(p.get("ema_filter") or 0)
    trend = _ema(sc, span) if span else None          # same as live: the day's 1-minute closes, seeded with the first
    setups: List[Dict[str, Any]] = []
    for side, d, level in (("CE", 1, high), ("PE", -1, low)):
        beyond = (b_close - level) * d
        span = b_high - b_low
        body_ok = np.where(span > 0, np.abs(b_close - b_open) / np.where(span > 0, span, 1) * 100 >= p["min_break_body_pct"], False) & ((b_close - b_open) * d > 0)
        ratio = p["min_break_volume_ratio"]
        vol_ok = (ratio <= 0) | (base <= 0) | (b_vol == 0) | (b_vol / b_count >= ratio * base)
        vwap_ok = (~np.bool_(p["vwap_filter"])) | ((b_close - vwap[b_last]) * d > 0)
        ema_ok = ((b_close - trend[b_last]) * d > 0) if trend is not None else True
        confirm = complete & (beyond > buf) & body_ok & vol_ok & vwap_ok & ema_ok
        false_close = complete & (beyond < -fail)
        inside = complete & (beyond < 0)
        far = sh if d > 0 else sl
        touch_px = sl if d > 0 else sh
        retouch = (touch_px - level) * d <= zone                     # later candles back in the zone move the trigger
        touch = retouch & ((sc - level) * d >= -fail)                 # the first retest must also hold the level
        bounce_base = (sc - level) * d > buf
        j = 0
        while j < len(confirm):
            jb = _first(confirm, j)
            if jb < 0:
                break
            tb = int(b_last[jb])                                   # last minute of the breakout candle
            jf = _first(false_close, jb + 1)
            false_at = int(b_last[jf]) if jf >= 0 else len(m)
            expire_at = _first(m - m[tb] > timeout, tb + 1)
            expire_at = len(m) if expire_at < 0 else expire_at
            if not p["require_retest"]:
                setups.append({"side": side, "d": d, "level": level, "decide": tb, "pivot": None, "kind": "breakout", "break": t[tb]})
                rearm = _first(inside, jb + 1)
                if rearm < 0:
                    break
                j = rearm + 1
                continue
            limit = min(false_at, expire_at)                         # 1-minute retest logic runs up to the false-break minute
            ft = _first(touch[: limit + 1] if limit < len(m) else touch, tb + 1)
            ft = ft if 0 <= ft < min(expire_at, false_at + 1) else -1
            bounce_i = -1
            if ft >= 0:
                idx = np.arange(len(m))
                last_touch = np.maximum.accumulate(np.where(retouch & (idx >= ft), idx, -1))
                prev = np.r_[-1, last_touch[:-1]]
                trigger = np.where(prev >= 0, far[np.maximum(prev, 0)], np.nan)
                with np.errstate(invalid="ignore"):
                    ok = (idx > ft) & (prev >= 0) & ((sc - trigger) * d > 0) & bounce_base & (idx < expire_at) & (idx <= false_at)
                bounce_i = _first(ok, ft + 1)
            if bounce_i >= 0:
                touches = np.flatnonzero(retouch[ft:bounce_i]) + ft
                pivot = float(touch_px[touches].min() if d > 0 else touch_px[touches].max())
                setups.append({"side": side, "d": d, "level": level, "decide": bounce_i, "pivot": pivot, "kind": "retest bounce", "break": t[tb],
                               "trigger": float(far[last_touch[bounce_i - 1]])})
                after_setup = _first(complete & (b_last > bounce_i) & (beyond < 0))   # missed after a rejected setup: re-arm on a close inside
                if after_setup < 0:
                    break
                j = after_setup + 1
                continue
            if jf >= 0 and false_at < expire_at:                     # false breakout first: watch again
                if p["trade_false_breakout"]:
                    extreme = float(far[tb + 1: false_at + 1].max() if d > 0 else far[tb + 1: false_at + 1].min()) if false_at > tb else float(far[tb])
                    setups.append({"side": "PE" if side == "CE" else "CE", "d": -d, "level": level, "decide": false_at, "pivot": extreme,
                                   "kind": "false breakout reversal", "break": t[tb]})
                note.setdefault("false_breaks", []).append(f"{side} {t[false_at]}")
                j = jf + 1
                continue
            rearm = _first(complete & (b_last >= expire_at) & (beyond < 0))   # no retest in time: missed until a close back inside
            if rearm < 0:
                break
            j = rearm + 1
    trades: List[Dict[str, Any]] = []
    busy_until, realized, done = -1, 0.0, set()
    entry_start = p["entry_start"] or f"{end_m // 60:02d}:{end_m % 60:02d}"
    for s in sorted(setups, key=lambda x: x["decide"]):
        i = s["decide"] + 1                                          # decided at the candle close, filled at the next minute
        if i >= len(m) or i <= busy_until or len(trades) >= p["max_trades"] or realized <= -p["daily_loss"]:
            continue
        if p["one_per_side"] and s["side"] in done:
            continue
        if not entry_start <= t[i] <= p["entry_end"]:
            continue
        result = _orb_trade(day, p, s, i, high, low, width, spread, realized)
        if result is None:
            continue
        if isinstance(result, str):
            note.setdefault("rejected", []).append(f"{s['side']} {t[i]}: {result}")
            continue
        trades.append(result)
        realized += result["net"]
        busy_until = day["t"].tolist().index(result["exit_time"]) if result["exit_time"] in day["t"] else len(m)
        done.add(s["side"])
        if result["reason"] == "daily_loss":
            break                                                    # the live algo halts for the day
    return trades, note


def _orb_trade(day, p, s, i, high, low, width, spread, realized=0.0):
    t, m, so, sh, sl = day["t"], day["m"], day["so"], day["sh"], day["sl"]
    side, d = s["side"], s["d"]
    strikes = day["strikes"]
    if not strikes:
        return "no option prices"
    spot = so[i]
    atm = min(strikes, key=lambda k: abs(k - spot))
    at = strikes.index(atm) + (-1 if side == "CE" else 1) * int(p["itm_strikes"])
    if not 0 <= at < len(strikes) or (strikes[at], side) not in day["options"]:
        return "in-the-money strike has no prices"
    strike = strikes[at]
    opt = day["options"][(strike, side)]
    pcr = _chain_filters(day, p, side, i, atm)
    if isinstance(pcr, str):
        return pcr
    entry_px = opt["o"][i]
    if not np.isfinite(entry_px) or entry_px <= 0:
        return "no option price at entry"
    entry = entry_px + spread / 2
    if 100 * spread / entry > p["max_spread_pct"]:
        return "assumed spread too wide for the premium"
    if p.get("exit_mode") == "rupees":
        return _rupee_trade(day, p, s, i, strike, opt, entry, spread, realized, pcr)
    # stop and target on the underlying, as in the live algo
    level = s["level"]
    if s["kind"] == "false breakout reversal":
        basis = s["pivot"]
    elif p["stop_basis"] == "retest" and s.get("pivot") is not None:
        basis = s["pivot"]
    elif p["stop_basis"] == "range_mid":
        basis = (high + low) / 2
    else:
        basis = level - d * p["fail_close_pct"] / 100 * width
    ref = so[i]
    stop_ref = basis - d * p["stop_buffer_pct"] / 100 * width
    risk_pts = (ref - stop_ref) * d
    if risk_pts <= 0:
        return "price already beyond the stop"
    target_ref = ref + d * p["target_r"] * risk_pts if p["target_mode"] == "risk" else level + d * p["target_range_mult"] * width
    exit_i, reason, exit_, trail_i = _underlying_exit(day, p, d, i, opt, entry, ref, stop_ref, target_ref, spread, realized)
    return _trade(day, p, side, strike, int(p["lots"]), i, entry, exit_i, exit_, reason,
                  {"setup": s["kind"], "break": s["break"], "level": round(level, 2), "spot_in": round(ref, 2), "stop_ref": round(stop_ref, 2),
                   "target_ref": round(target_ref, 2), "pcr": pcr, "trailed": bool(0 <= trail_i < exit_i)})


def _chain_filters(day, p, side, i, atm):
    """PCR and change in OI at minute i: the PCR (or None), or why the trade is not taken."""
    strikes = day["strikes"]
    # option chain filters at the entry minute: PCR over ATM +/- chain_strikes, change in OI near ATM since the open
    window = [k for k in strikes if abs(strikes.index(k) - strikes.index(atm)) <= int(p["chain_strikes"])]
    near = [k for k in strikes if abs(strikes.index(k) - strikes.index(atm)) <= 2]
    oi_now = lambda k, kind: day["options"].get((k, kind), {}).get("oi", np.array([np.nan]))[i - 1] if (k, kind) in day["options"] else np.nan
    oi_open = lambda k, kind: _first_valid(day["options"][(k, kind)]["oi"]) if (k, kind) in day["options"] else np.nan
    ce_oi = np.nansum([oi_now(k, "CE") for k in window])
    pe_oi = np.nansum([oi_now(k, "PE") for k in window])
    pcr = pe_oi / ce_oi if ce_oi > 0 else None
    ce_add = np.nansum([oi_now(k, "CE") - oi_open(k, "CE") for k in near])
    pe_add = np.nansum([oi_now(k, "PE") - oi_open(k, "PE") for k in near])
    if p["pcr_filter"] and pcr is not None and ((side == "CE" and pcr < p["pcr_min_ce"]) or (side == "PE" and pcr > p["pcr_max_pe"])):
        return f"PCR {pcr:.2f}"
    if p["oi_filter"] and ((side == "CE" and pe_add < ce_add) or (side == "PE" and ce_add < pe_add)):
        return "change in OI against the trade"
    return None if pcr is None else round(float(pcr), 2)


def _underlying_exit(day, p, d, i, opt, entry, ref, stop_ref, target_ref, spread, realized, inside=False, ema_i=-1):
    """When and where a trade with its stop and target on the underlying ends: (minute, reason, price sold at, minute the stop
    moved to entry). inside: the entry fell inside minute i, so the option's high and low of that minute are not used and
    its target counts only if the minute closes beyond it. ema_i: the minute an EMA exit sells at its open."""
    t, m, sh, sl, sc = day["t"], day["m"], day["sh"], day["sl"], day["sc"]
    risk_pts = (ref - stop_ref) * d
    adverse = sl if d > 0 else sh
    favour = (sh if d > 0 else sl).copy()
    if inside:
        favour[i] = sc[i]
    rest = np.arange(len(m)) >= i
    quoted = np.arange(len(m)) > i if inside else rest              # minutes whose option high and low came after the entry
    trail_i = _first(rest & ((favour - ref) * d >= risk_pts * p["trail_breakeven_r"])) if p["trail_breakeven_r"] else -1
    stop_line = np.full(len(m), stop_ref)
    if trail_i >= 0:
        stop_line[trail_i + 1:] = ref                              # the stop moves to entry from the next minute
    stop_i = _first(rest & ((adverse - stop_line) * d <= 0))
    target_i = _first(rest & ((favour - target_ref) * d >= 0))
    prem_stop = entry * (1 - p["premium_stop_pct"] / 100) if p["premium_stop_pct"] else None
    prem_i = _first(quoted & (opt["l"] <= prem_stop)) if prem_stop else -1
    square_i = _first(rest & (t >= p["square_off"]))
    hold_i = _first(rest & (m - m[i] >= int(p["max_hold_min"]))) if p["max_hold_min"] else -1
    qty = int(p["lots"]) * day["units"]
    # option-price floors: the daily loss limit, the per-trade loss cap and the premium stop. A falling price meets the highest first.
    floors = [(_loss_limit_price(p, entry, qty, realized, spread), "daily_loss")]
    cap_points = algos.loss_cap_points(entry, qty, p) if p.get("loss_cap") else None
    if cap_points:
        floors.append((entry - cap_points, "loss_cap"))
    if prem_stop:
        floors.append((prem_stop, "premium_stop"))
    floor_px, floor_reason = max(floors)
    floor_i = _first(quoted & (opt["l"] <= floor_px))
    book_points = algos.profit_points(entry, qty, p.get("profit_book") or 0.0, p)
    book_px = entry + book_points if book_points else None
    book_i = _first(quoted & (opt["h"] - spread / 2 >= book_px)) if book_px else -1     # the bid reaches the profit price
    lock_i, lock_px = -1, None
    arm_px, keep_px = algos.profit_lock_prices(entry, qty, p)
    if arm_px:
        arm_i = _first(quoted & (opt["h"] - spread / 2 >= arm_px))                      # the bid reaches the trigger
        if arm_i >= 0:                                                                # it can sell from the next minute
            lock_px = keep_px
            lock_i = _first((np.arange(len(m)) > arm_i) & (opt["l"] - spread / 2 <= lock_px))
    events = [(x, r) for x, r in ((floor_i, floor_reason), (stop_i, "stop"), (lock_i, "profit_lock"), (book_i, "profit_book"), (target_i, "target"), (ema_i, "ema_exit"), (hold_i, "time"), (square_i, "square_off")) if x >= 0]
    if events:
        order = {"stop": 0, "profit_lock": 0.5, floor_reason: 1, "profit_book": 2, "target": 3, "ema_exit": 3.5, "time": 4, "square_off": 5}
        exit_i, reason = min(events, key=lambda e: (e[0], order[e[1]]))
        if reason == "stop" and floor_i == exit_i and floor_px >= opt["c"][exit_i]:
            reason = floor_reason             # same minute: the floor sits above where the underlying stop leaves the option
    else:
        exit_i, reason = len(m) - 1, "day_end"
    if reason in ("daily_loss", "loss_cap", "premium_stop"):
        px = min(floor_px, opt["o"][exit_i])
    elif reason == "profit_lock":
        px = min(lock_px, opt["o"][exit_i] - spread / 2) + spread / 2        # sold at the bid; a gap down sells lower
    elif reason == "profit_book":
        px = max(book_px, opt["o"][exit_i] - spread / 2) + spread / 2      # sold at the bid; a gap up sells higher
    elif reason in ("time", "square_off", "ema_exit"):
        px = opt["o"][exit_i]
    else:
        px = opt["c"][exit_i]
    exit_ = max(px - spread / 2, 0.05)
    return exit_i, reason, exit_, trail_i


# ---------------------------------------------------------------------------------------------------------- mother candle
def mother_day(day: Dict[str, Any], p: Dict[str, Any], spread: float, prior: Optional[Dict[str, Any]] = None, trade: bool = True,
               finder=mother.find_setup):
    """Mother candle breakout on one day: (trades, note, what the next day needs). `prior` is what the day before returned;
    trade=False only carries the average candle and the EMA forward (a day the model does not trade). finder: the setup
    rule, mother.find_setup or mother.find_zone_setup (RSS)."""
    t, m, so, sh, sl, sc = day["t"], day["m"], day["so"], day["sh"], day["sl"], day["sc"]
    size, span = int(p["candle_min"]), int(p["ema_exit"]) or 20
    segment = day.get("segment", "NSE_FO")
    start = _minutes(session_start(segment))
    candles = [{"t": str(t[i]), "o": float(so[i]), "h": float(sh[i]), "l": float(sl[i]), "c": float(sc[i])} for i in range(len(t)) if np.isfinite(sc[i])]
    bars = mother.bars_of(candles, size, start, 24 * 60 + size)
    earlier = (prior or {}).get("ranges", [])
    averages = mother.ema_series([b["c"] for b in bars], span, (prior or {}).get("ema"))
    note = {"date": day["day"], "setups": 0, "skipped": []}
    after = {"ranges": (earlier + [b["h"] - b["l"] for b in bars])[-int(p["atr_candles"]):], "ema": averages[-1] if averages else (prior or {}).get("ema")}
    trades: List[Dict[str, Any]] = []
    if not trade:
        return trades, note, after
    first, realized, most = p["entry_start"] or session_start(segment), 0.0, int(p.get("max_open") or 1)
    ends: List[int] = []                                 # the minute each trade ends
    over = len(t)                                        # the minute the daily loss limit ends the day
    found = []
    for at in range(len(bars)):
        s = finder(bars, at, p, earlier)
        if s is None:
            continue
        note["setups"] += 1
        if not s["ok"]:
            note["skipped"].append(f"{s['t']} weak breakout")
            continue
        d = 1 if s["side"] == "CE" else -1
        window = (m >= s["m"] + size) & (m < s["until"])
        far, near = (sh, sl) if d > 0 else (sl, sh)
        hit, void = _first(window & ((far - s["level"]) * d > 0)), _first(window & ((near - s["opposite"]) * d < 0))
        if hit < 0 or 0 <= void < hit or (void == hit and (so[hit] - s["level"]) * d <= 0):
            continue                                     # no break, or the other end broke first (or in the same minute: not taken)
        found.append((hit, s, d))
    for i, s, d in sorted(found, key=lambda x: (x[0], x[1]["m"])):
        if i > over:
            break                                        # the live algo halts for the day
        why = None
        held = [x for x, end in zip(trades, ends) if i <= end]
        if len(held) >= most:
            why = "a position is open" if most == 1 else f"{most} positions are open"
        elif len(trades) >= int(p["max_trades"]):
            why = f"{len(trades)} trades done"
        elif not first <= t[i] <= p["entry_end"]:
            why = "outside entry time"
        result = why or _mother_trade(day, p, s, i, d, bars, averages, spread, sum(x["net"] for x in trades if not any(x is y for y in held)),
                                      sum(x["entry"] * x["qty"] for x in held))
        if isinstance(result, str):
            note["skipped"].append(f"{s['t']} {s['side']}: {result}")
            continue
        trades.append(result)
        realized += result["net"]
        ends.append(int(_first(t == result["exit_time"])))
        if result["reason"] == "daily_loss" or realized <= -p["daily_loss"]:
            over = min(over, max(ends))
    return trades, note, after


def _mother_trade(day, p, s, i, d, bars, averages, spread, realized, used=0.0):
    m, so, side, size = day["m"], day["so"], s["side"], int(p["candle_min"])
    strikes = day["strikes"]
    if not strikes:
        return "no option prices"
    gap = (so[i] - s["level"]) * d > 0
    ref = float(so[i]) if gap else s["level"]
    atm = min(strikes, key=lambda k: abs(k - ref))
    at = strikes.index(atm) + (-1 if side == "CE" else 1) * int(p["itm_strikes"])
    if not 0 <= at < len(strikes) or (strikes[at], side) not in day["options"]:
        return "the strike has no prices"
    strike = strikes[at]
    opt = day["options"][(strike, side)]
    chain = _chain_filters(day, p, side, i, atm)
    if isinstance(chain, str):
        return chain
    entry_px = opt["o"][i] if gap else opt["c"][i]
    if not np.isfinite(entry_px) or entry_px <= 0:
        return "no option price at entry"
    entry = entry_px + spread / 2
    if 100 * spread / entry > p["max_spread_pct"]:
        return "assumed spread too wide for the premium"
    if entry * int(p["lots"]) * day["units"] > min(p["capital"], p["capital"] + realized) - used:
        return "capital does not cover the premium"
    risk = (ref - s["stop"]) * d
    if risk <= 0:
        return "price already beyond the stop"
    target = ref + d * p["target_r"] * risk
    ema_i = -1
    if p["ema_exit"]:
        crossed = mother.ema_crossed_back(bars, averages, int(m[i]), size, d)
        if crossed is not None:
            ema_i = _first(m >= bars[crossed]["m"] + size)
    exit_i, reason, exit_, trail_i = _underlying_exit(day, p, d, i, opt, entry, ref, s["stop"], target, spread, realized, inside=not gap, ema_i=ema_i)
    return _trade(day, p, side, strike, int(p["lots"]), i, entry, exit_i, exit_, reason,
                  {"setup": "mother candle breakout", "break": s["t"], "mother": s["mother_t"], "level": round(s["level"], 2), "spot_in": round(ref, 2), "stop_ref": round(s["stop"], 2),
                   "target_ref": round(target, 2), "pcr": chain, "trailed": bool(0 <= trail_i < exit_i)})


def _rupee_trade(day, p, s, i, strike, opt, entry, spread, realized, pcr):
    """ORB with fixed rupee exits: the option is sold when it reaches the price that nets +rupee_target after charges,
    or the one that loses rupee_stop including charges (the stop first if one minute reaches both)."""
    t, m = day["t"], day["m"]
    qty = int(p["lots"]) * day["units"]
    exits = algos.rupee_exits(entry, qty, p)
    if exits is None:
        return "charges exceed the rupee stop"
    stop_px, target_px = entry - exits[0], entry + exits[1]
    loss_px = _loss_limit_price(p, entry, qty, realized, spread)
    out_px, out_reason = max((stop_px, "stop"), (loss_px, "daily_loss"))     # a falling price meets the higher level first
    rest = np.arange(len(m)) >= i
    down_i = _first(rest & (opt["l"] <= out_px))
    target_i = _first(rest & (opt["h"] >= target_px))
    square_i = _first(rest & (t >= p["square_off"]))
    hold_i = _first(rest & (m - m[i] >= int(p["max_hold_min"]))) if p["max_hold_min"] else -1
    events = [(x, r) for x, r in ((down_i, out_reason), (target_i, "target"), (hold_i, "time"), (square_i, "square_off")) if x >= 0]
    if events:
        order = {out_reason: 0, "target": 1, "time": 2, "square_off": 3}
        exit_i, reason = min(events, key=lambda e: (e[0], order[e[1]]))
    else:
        exit_i, reason = len(m) - 1, "day_end"
    if reason in ("stop", "daily_loss"):
        px = min(out_px, opt["o"][exit_i])                           # a gap down fills below the stop
    elif reason == "target":
        px = max(target_px, opt["o"][exit_i])
    elif reason in ("time", "square_off"):
        px = opt["o"][exit_i]
    else:
        px = opt["c"][exit_i]
    exit_ = max(px - spread / 2, 0.05)
    return _trade(day, p, s["side"], strike, int(p["lots"]), i, entry, exit_i, exit_, reason,
                  {"setup": s["kind"], "break": s["break"], "level": round(s["level"], 2), "spot_in": round(float(day["so"][i]), 2),
                   "stop_points": exits[0], "target_points": exits[1], "pcr": pcr})


def _loss_limit_price(p: Dict[str, Any], entry: float, qty: float, realized: float, spread: float) -> float:
    """Option price at which the day's net P&L (realized, this trade at the bid, both orders' charges) reaches the
    daily loss limit. The live algo exits on the tick that reaches it."""
    charges = algos.side_charges(entry, qty, True, p) + algos.side_charges(entry, qty, False, p)
    return entry + spread / 2 + (-p["daily_loss"] - realized + charges) / qty


def _first_valid(values: np.ndarray) -> float:
    ok = np.flatnonzero(np.isfinite(values))
    return float(values[ok[0]]) if len(ok) else np.nan


# ---------------------------------------------------------------------------------------------------------- scalper
def _ema(values: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(values).ewm(span=n, adjust=False).mean().to_numpy()


def scalper_day(day: Dict[str, Any], p: Dict[str, Any], spread: float, segment: str = "NSE_FO") -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    t, m = day["t"], day["m"]
    use_future = p["signal_source"] == "future" and np.isfinite(day["fc"]).sum() > 30
    o, h, l, c = (day["fo"], day["fh"], day["fl"], day["fc"]) if use_future else (day["so"], day["sh"], day["sl"], day["sc"])
    note: Dict[str, Any] = {"date": day["day"], "signals": 0}
    if np.isnan(c).all():
        note["skip"] = "no signal prices"
        return [], note
    nb = int(p["breakout_candles"])
    # everything below uses the candles completed before minute i
    hi = pd.Series(h).rolling(nb).max().shift(1).to_numpy()
    lo = pd.Series(l).rolling(nb).min().shift(1).to_numpy()
    fast = np.r_[np.nan, _ema(np.nan_to_num(c, nan=np.nanmean(c)), int(p["ema_fast"]))[:-1]]
    slow = np.r_[np.nan, _ema(np.nan_to_num(c, nan=np.nanmean(c)), int(p["ema_slow"]))[:-1]]
    vwap = np.r_[np.nan, _vwap(h, l, c, day["fv"])[:-1]]
    count = np.arange(len(m))
    width = hi - lo
    with np.errstate(invalid="ignore"):
        base = (count >= max(int(p["ema_slow"]), nb)) & (t >= p["entry_start"]) & (t <= p["entry_end"]) & (width >= p["range_min"]) & (width <= p["range_max"])
        long_px = np.maximum(hi, o)                               # the first price above the level (an open above it is a gap)
        short_px = np.minimum(lo, o)
        vwap_long = ~np.bool_(p["vwap_filter"]) | (long_px > vwap)
        vwap_short = ~np.bool_(p["vwap_filter"]) | (short_px < vwap)
        long_sig = base & (h > hi) & vwap_long & (fast > slow)
        short_sig = base & (l < lo) & vwap_short & (fast < slow)
    candidates = np.flatnonzero(long_sig | short_sig)
    note["signals"] = int(len(candidates))
    trades: List[Dict[str, Any]] = []
    realized, free_at, used = 0.0, -1, {"CE": None, "PE": None}
    per_trade = p.get("trade_risk") or p["daily_loss"] / p["max_trades"]
    for i in candidates:
        if i < free_at or len(trades) >= p["max_trades"] or realized <= -p["daily_loss"]:
            continue
        risk = min(per_trade, p["daily_loss"] + realized)
        if risk < p["min_trade_risk"]:
            break
        if long_sig[i] and short_sig[i]:
            side = "CE" if abs(o[i] - hi[i]) <= abs(o[i] - lo[i]) else "PE"     # both levels broken in one minute: the nearer one first
        else:
            side = "CE" if long_sig[i] else "PE"
        level = hi[i] if side == "CE" else lo[i]
        if used[side] == level:
            continue
        used[side] = level
        trigger = long_px[i] if side == "CE" else short_px[i]
        span = (h[i] - o[i]) if side == "CE" else (o[i] - l[i])
        frac = float(np.clip((trigger - o[i]) / span if side == "CE" and span > 0 else (o[i] - trigger) / span if span > 0 else 0.0, 0.0, 1.0))
        pick = _scalper_pick(day, p, side, i, frac, risk, realized, spread, segment)
        if pick is None:
            note.setdefault("no_strike", []).append(t[i])
            continue
        trade, exit_i = _scalper_exit(day, p, side, i, pick, spread, realized)
        trades.append(trade)
        realized += trade["net"]
        free_at = exit_i + max(1, math.ceil(int(p["cooldown_sec"]) / 60))
        if trade["reason"] == "daily_loss":
            break                                                    # the live algo halts for the day
    return trades, note


def _scalper_pick(day, p, side, i, frac, risk, realized, spread, segment):
    strikes = day["strikes"]
    if not strikes:
        return None
    spot = day["so"][i] if np.isfinite(day["so"][i]) else day["sc"][i - 1]
    atm = min(strikes, key=lambda k: abs(k - spot))
    at = strikes.index(atm)
    each = int(p["strikes_each_side"])
    window = strikes[max(0, at - each): at + each + 1]
    units = day["units"]
    ce, pe = day["options"].get((atm, "CE")), day["options"].get((atm, "PE"))
    forward = atm + ce["c"][i - 1] - pe["c"][i - 1] if ce is not None and pe is not None and np.isfinite(ce["c"][i - 1]) and np.isfinite(pe["c"][i - 1]) else spot
    moment = datetime.fromisoformat(f"{day['day']}T{day['t'][i]}:30")
    years = years_to(segment, day["expiry"], moment)
    cash = min(p["capital"], p["capital"] + realized)
    rows = [k for k in window if (k, side) in day["options"]]
    if not rows or years <= 0:
        return None
    opts = [day["options"][(k, side)] for k in rows]
    if day.get("close_only"):
        # history with only a closing price per minute for the signal: the breakout is known at the minute's close,
        # so the option is bought at that close, never at the minute's open (that would see the move before buying)
        mid = np.array([op["c"][i] for op in opts])
    else:
        mid = np.array([op["o"][i] + frac * (op["h"][i] - op["o"][i]) for op in opts])
    ask = mid + spread / 2
    strikes_a = np.array(rows)
    vols = black76.implied_vol(mid, forward, strikes_a, years, side == "CE")
    delta = np.abs(black76.delta(forward, strikes_a, years, vols, side == "CE"))
    lots = np.floor(cash / (ask * units))
    qty = lots * units
    scale = units if p["volume_in_quantity"] else 1.0
    volume = np.array([op["v"][:i].sum() for op in opts]) / scale
    oi = np.array([op["oi"][i - 1] for op in opts]) / scale
    best = None
    for n, strike in enumerate(rows):
        if not (np.isfinite(mid[n]) and mid[n] > 0 and lots[n] >= 1):
            continue
        if spread > p["max_spread"] + 1e-9:
            continue
        if p["min_volume"] and volume[n] < p["min_volume"]:
            continue
        if p["min_oi"] and np.isfinite(oi[n]) and oi[n] < p["min_oi"]:
            continue
        if not (np.isfinite(delta[n]) and p["delta_min"] <= delta[n] <= p["delta_max"]):
            continue
        fee = algos.round_trip(ask[n], ask[n], qty[n], p)
        stop = math.floor(((risk - fee) / qty[n] - p["stop_slippage"]) / 0.05 + 1e-9) * 0.05
        gain = math.ceil(((p["reward_ratio"] * risk + fee) / qty[n]) / 0.05 - 1e-9) * 0.05
        if stop <= 0 or stop < p["min_stop_spreads"] * spread - 1e-9:
            continue
        score = (stop - spread) / (stop + gain)
        if best is None or score > best["score"]:
            best = {"strike": strike, "ask": float(ask[n]), "lots": int(lots[n]), "stop": stop, "gain": gain, "score": round(score, 3), "delta": round(float(delta[n]), 3)}
    return best


def _scalper_exit(day, p, side, i, pick, spread, realized=0.0):
    t, m = day["t"], day["m"]
    opt = day["options"][(pick["strike"], side)]
    entry = pick["ask"]
    stop_px, target_px = entry - pick["stop"], entry + pick["gain"]
    loss_px = _loss_limit_price(p, entry, pick["lots"] * day["units"], realized, spread)
    hold_end = _minutes(t[i]) + math.ceil(int(p["max_hold_sec"]) / 60)
    exit_i, reason, px = len(m) - 1, "day_end", opt["c"][-1]
    # a falling price reaches the higher of the stop and the daily-loss level first
    first_out = max((stop_px, "stop"), (loss_px, "daily_loss"))
    if day.get("close_only"):
        pass                                                      # bought at the signal minute's close: the trade starts with the next minute
    elif opt["c"][i] <= first_out[0]:                             # entry minute: only its close is known to come after the entry
        exit_i, reason, px = i, first_out[1], min(first_out[0], opt["c"][i])
    elif opt["h"][i] >= target_px and opt["c"][i] >= entry:
        exit_i, reason, px = i, "target", target_px
    if day.get("close_only") or reason == "day_end":
        for j in range(i + 1, len(m)):
            if t[j] >= p["square_off"]:
                exit_i, reason, px = j, "square_off", opt["o"][j]
                break
            if m[j] >= hold_end:
                exit_i, reason, px = j, "time", opt["o"][j]
                break
            if opt["l"][j] <= first_out[0]:                       # a stop and a target in one minute: the stop
                exit_i, reason, px = j, first_out[1], min(first_out[0], opt["o"][j])
                break
            if opt["h"][j] >= target_px:
                exit_i, reason, px = j, "target", max(target_px, opt["o"][j])
                break
    exit_ = max(px - spread / 2, 0.05)
    trade = _trade(day, p, side, pick["strike"], pick["lots"], i, entry, exit_i, exit_, reason,
                   {"delta": pick["delta"], "score": pick["score"], "stop_points": round(pick["stop"], 2), "target_points": round(pick["gain"], 2)})
    return trade, exit_i


# ---------------------------------------------------------------------------------------------------------- run
def summarize(trades: List[Dict[str, Any]], days: List[str]) -> Dict[str, Any]:
    nets = np.array([x["net"] for x in trades]) if trades else np.array([])
    daily = {d: 0.0 for d in days}
    for x in trades:
        daily[x["date"]] = round(daily.get(x["date"], 0.0) + x["net"], 2)
    curve = np.cumsum([daily[d] for d in sorted(daily)]) if daily else np.array([])
    drawdown = curve - np.maximum.accumulate(np.r_[0.0, curve])[1:] if len(curve) else np.array([0.0])
    wins, losses = nets[nets > 0], nets[nets <= 0]
    return {"trades": int(len(nets)), "days": len(days), "days_traded": len({x["date"] for x in trades}), "net": round(float(nets.sum()), 2),
            "gross": round(float(sum(x["gross"] for x in trades)), 2), "costs": round(float(sum(x["costs"] for x in trades)), 2),
            "win_rate": round(100.0 * len(wins) / len(nets), 1) if len(nets) else None, "avg_win": round(float(wins.mean()), 2) if len(wins) else None,
            "avg_loss": round(float(losses.mean()), 2) if len(losses) else None,
            "profit_factor": round(float(wins.sum() / -losses.sum()), 2) if len(losses) and losses.sum() < 0 else None,
            "max_drawdown": round(float(drawdown.min()), 2) if len(drawdown) else 0.0, "best_day": round(max(daily.values()), 2) if daily else None,
            "worst_day": round(min(daily.values()), 2) if daily else None, "daily": daily,
            "reasons": {r: sum(1 for x in trades if x["reason"] == r) for r in sorted({x["reason"] for x in trades})}}


def _dte_map(days: List[str], expiries: List[str]) -> Dict[str, Tuple[Optional[str], Optional[int]]]:
    """Each day's nearest expiry and trading days to it. Days in the list are the trading days; past their end the
    weekday count is used."""
    position = {d: i for i, d in enumerate(days)}
    out: Dict[str, Tuple[Optional[str], Optional[int]]] = {}
    for day in days:
        later = [e for e in expiries if e >= day]
        if not later:
            out[day] = (None, None)
            continue
        nearest = later[0]
        if nearest in position:
            out[day] = (nearest, position[nearest] - position[day])
        else:
            out[day] = (nearest, (len(days) - position[day]) + algos.days_to_expiry(days[-1], nearest) - 1 if nearest > days[-1] else algos.days_to_expiry(day, nearest))
    return out


def skip_reason(day: Dict[str, Any], p: Dict[str, Any]) -> str:
    """Why the day is not traded (event day, expiry day, days to expiry), or blank."""
    if day["day"] in p["event_days"]:
        return "event day"
    nearest = day.get("nearest") or day["expiry"]
    if not p["trade_on_expiry_day"] and nearest == day["day"]:
        return "expiry day"
    allowed = p.get("trade_dte") or []
    if allowed and day.get("dte") is not None and int(day["dte"]) not in allowed:
        return f"{day['dte']} day(s) to expiry"
    return ""


def run(algo: str, params: Dict[str, Any], history: History, start: str, end: str, spread: float = 0.3) -> Dict[str, Any]:
    started = time.monotonic()
    p = params
    each = int(p.get("strikes_each_side") or p.get("chain_strikes") or 10) + int(p.get("itm_strikes") or 0)
    days = history.load(start, end, p["expiry_rule"], each)
    loaded = time.monotonic()
    trades, notes, prior = [], [], None
    finder = mother.find_zone_setup if algo == "rss" else mother.find_setup
    for day in days:
        day["segment"] = history.segment
        why = skip_reason(day, p)
        if why:
            notes.append({"date": day["day"], "skip": why})
            if algo in ("mother", "rss"):
                _, _, prior = mother_day(day, p, spread, prior, trade=False, finder=finder)
            continue
        if algo in ("mother", "rss"):
            made, note, prior = mother_day(day, p, spread, prior, finder=finder)
        else:
            made, note = (scalper_day(day, p, spread, history.segment) if algo == "scalper" else orb_day(day, p, spread))
        trades += made
        notes.append(note)
    return plain({"algo": algo, "underlying": history.underlying, "start": start, "end": end, "assumed_spread": spread, "summary": summarize(trades, [d["day"] for d in days]),
                  "trades": trades, "days": notes, "limits": LIMITS, "api_calls": history.calls,
                  "seconds": {"data": round(loaded - started, 2), "compute": round(time.monotonic() - loaded, 3)}})


def plain(value):
    """NumPy numbers and strings to plain Python, so a result can go out as JSON."""
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value

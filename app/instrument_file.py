"""Broker instrument files: every listed stock, future and option, used to pick legs for manual paper trades.

Upstox publishes complete.json.gz and Angel One publishes its scrip master. Each is downloaded only when you press
Download or Refresh, saved in runtime/cache under a new name, and the previous file is then deleted. Picking legs
reads the saved copy, so no network call is made while you choose.

Both files are converted to the same columns. A leg's key is what that broker's live feed uses: "NSE_FO|50978" for
Upstox, "2|35235" (feed exchange number|token) for Angel One.
"""
from __future__ import annotations

import gzip
import json
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import httpx
import pandas as pd

from .config import PROJECT_ROOT, cache_dir

URL = "https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz"
ANGEL_URL = "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json"
SOURCES = {"upstox": ("Upstox", URL), "angelone": ("Angel One", ANGEL_URL)}
IST = timezone(timedelta(hours=5, minutes=30))
TRADABLE = ("CE", "PE", "FUT", "EQ")
COLUMNS = ["key", "token", "symbol", "name", "segment", "exchange", "type", "underlying", "underlying_key", "underlying_type", "expiry", "strike", "lot_size", "units_per_lot", "tick"]
SEGMENT_LABELS = {"NSE_FO": "NSE F&O", "BSE_FO": "BSE F&O", "MCX_FO": "MCX", "NSE_EQ": "NSE equity", "BSE_EQ": "BSE equity", "NSE_COM": "NSE commodity",
                  "NCD_FO": "NSE currency", "BCD_FO": "BSE currency"}
# Share series that trade as ordinary stocks. Bonds, government securities and debt series are left out.
EQUITY_SERIES = {"NSE_EQ": {"EQ", "BE", "BZ", "SM", "ST"}, "BSE_EQ": {"A", "B", "T", "X", "XT", "M", "MT", "Z"}}
# Angel One exchange segments, their live feed exchange numbers and how strikes are scaled in the scrip master
ANGEL_SEGMENTS = {"NFO": "NSE_FO", "BFO": "BSE_FO", "MCX": "MCX_FO", "NSE": "NSE_EQ", "BSE": "BSE_EQ", "CDS": "NCD_FO"}
ANGEL_FEED = {"NSE": 1, "NFO": 2, "BSE": 3, "BFO": 4, "MCX": 5, "CDS": 13}
ANGEL_STRIKE_SCALE = {"CDS": 1e7}
ANGEL_NSE_SERIES = ("-EQ", "-BE", "-BZ", "-SM", "-ST")
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]

_lock = threading.Lock()
_cache: Dict[str, Dict[str, Any]] = {}


class InstrumentFileError(Exception):
    pass


def _check(broker: str) -> str:
    if broker not in SOURCES:
        raise InstrumentFileError(f"No instrument file for broker {broker!r}")
    return broker


def _meta_path(broker: str) -> Path:
    return cache_dir() / f"instruments_{broker}.json"


def _data_path(broker: str) -> Optional[Path]:
    meta = _meta(broker)
    if not meta:
        return None
    path = cache_dir() / meta["file"]
    return path if path.exists() else None


def _meta(broker: str) -> Optional[Dict[str, Any]]:
    path = _meta_path(_check(broker))
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None


def _expiry(value: Any) -> str:
    try:
        return datetime.fromtimestamp(int(value) / 1000, IST).date().isoformat()
    except (TypeError, ValueError, OSError):
        return ""


def condense(rows: Iterable[dict]) -> pd.DataFrame:
    """Upstox rows: keep the tradable ones and the fields a paper trade needs."""
    out = []
    for row in rows:
        segment, kind = str(row.get("segment") or ""), str(row.get("instrument_type") or "")
        if segment in EQUITY_SERIES:
            if kind not in EQUITY_SERIES[segment]:
                continue
            kind = "EQ"
        if kind not in TRADABLE or not row.get("instrument_key"):
            continue
        lot = float(row.get("lot_size") or 1)
        multiplier = float(row.get("qty_multiplier") or 1)
        # Quantity per lot that P&L is multiplied by. MCX gives it as qty_multiplier (natural gas 1250 mmBtu, gold 100,
        # gold mini 10, zinc 5000) while its lot_size field is not consistent. Other segments: lot_size x qty_multiplier
        # (NIFTY 65 x 1, NSE commodity natural gas 1 x 1250, USDINR 1 x 1000).
        units = (multiplier if row.get("qty_multiplier") else lot) if segment == "MCX_FO" else lot * multiplier
        expiry = _expiry(row.get("expiry")) if kind != "EQ" else ""
        out.append({"key": row["instrument_key"], "token": str(row.get("exchange_token") or ""), "symbol": str(row.get("trading_symbol") or row["instrument_key"]), "name": str(row.get("name") or ""),
                    "segment": segment, "exchange": str(row.get("exchange") or ""), "type": kind,
                    "underlying": str(row.get("underlying_symbol") or row.get("trading_symbol") or "").upper(),
                    "underlying_key": str(row.get("underlying_key") or (row["instrument_key"] if kind == "EQ" else "")),
                    "underlying_type": str(row.get("underlying_type") or ("EQUITY" if kind == "EQ" else "")),
                    "expiry": expiry, "strike": float(row.get("strike_price") or 0.0) if kind in ("CE", "PE") else 0.0,
                    "lot_size": lot, "units_per_lot": units, "tick": float(row.get("tick_size") or 0.0) / 100.0})   # Upstox gives paise: 5 is ₹0.05
    return pd.DataFrame(out, columns=COLUMNS)


def mcx_multipliers() -> Dict[str, float]:
    path = PROJECT_ROOT / "config" / "mcx_multipliers.json"
    try:
        return {k.upper(): float(v) for k, v in json.loads(path.read_text(encoding="utf-8"))["multipliers"].items()}
    except (OSError, ValueError, KeyError):
        return {}


def _angel_date(text: str) -> str:
    try:
        return datetime.strptime(str(text).title(), "%d%b%Y").date().isoformat()
    except ValueError:
        return ""


def _label(name: str, strike: float, kind: str, expiry: str) -> str:
    """A readable trading symbol in the Upstox style, for example NIFTY 25000 CE 25 NOV 26."""
    day = datetime.fromisoformat(expiry)
    when = f"{day.day:02d} {MONTHS[day.month - 1]} {day.year % 100:02d}"
    if kind == "FUT":
        return f"{name} FUT {when}"
    return f"{name} {strike:g} {kind} {when}"


def condense_angel(rows: Iterable[dict]) -> pd.DataFrame:
    """Angel One scrip master rows converted to the same columns as the Upstox file."""
    rows = [r for r in rows if r.get("exch_seg") in ANGEL_SEGMENTS]
    key = lambda r: f"{ANGEL_FEED[r['exch_seg']]}|{r['token']}"
    index, equity, futures = {}, {}, {}
    for r in rows:
        exch, kind, name = r.get("exch_seg"), r.get("instrumenttype") or "", str(r.get("name") or "").upper()
        if kind == "AMXIDX":
            index[(exch, name)] = key(r)
        elif kind == "" and exch == "NSE" and str(r.get("symbol", "")).endswith("-EQ"):
            equity[("NSE", name)] = key(r)
        elif kind == "" and exch == "BSE":
            equity.setdefault(("BSE", name), key(r))
        elif kind.startswith("FUT"):
            expiry = _angel_date(r.get("expiry"))
            if expiry:
                futures.setdefault((exch, name), []).append((expiry, key(r)))
    for items in futures.values():
        items.sort()
    multipliers = mcx_multipliers()
    out = []
    for r in rows:
        exch, kind, name, symbol = r["exch_seg"], r.get("instrumenttype") or "", str(r.get("name") or "").upper(), str(r.get("symbol") or "")
        segment = ANGEL_SEGMENTS[exch]
        try:
            lot = float(r.get("lotsize") or 1)
            tick = float(r.get("tick_size") or 0) / 100.0
        except ValueError:
            continue
        if kind == "":
            if exch == "NSE" and not symbol.endswith(ANGEL_NSE_SERIES):
                continue
            if exch == "BSE" and not name:
                continue
            out.append({"key": key(r), "token": str(r["token"]), "symbol": symbol.rsplit("-", 1)[0] if exch == "NSE" else symbol, "name": name, "segment": segment,
                        "exchange": exch, "type": "EQ", "underlying": (symbol.rsplit("-", 1)[0] if exch == "NSE" else symbol).upper(), "underlying_key": key(r),
                        "underlying_type": "EQUITY", "expiry": "", "strike": 0.0, "lot_size": 1.0, "units_per_lot": 1.0, "tick": tick})
            continue
        if kind.startswith("OPT") and kind not in ("OPTIRC",) and symbol[-2:] in ("CE", "PE"):
            option = symbol[-2:]
        elif kind.startswith("FUT") and kind != "FUTIRC":
            option = "FUT"
        else:
            continue
        expiry = _angel_date(r.get("expiry"))
        if not expiry:
            continue
        try:
            strike = float(r.get("strike") or 0) / ANGEL_STRIKE_SCALE.get(exch, 100.0) if option in ("CE", "PE") else 0.0
        except ValueError:
            continue
        spot_exch = {"NFO": "NSE", "BFO": "BSE"}.get(exch, exch)
        under, under_type = index.get((spot_exch, name)), "INDEX"
        if under is None and exch in ("NFO", "BFO"):
            under, under_type = equity.get((spot_exch, name)), "EQUITY"
        if under is None:
            later = [k for e, k in futures.get((exch, name), []) if e >= expiry]
            under = later[0] if later else ""
            under_type = {"MCX": "COM", "CDS": "CUR"}.get(exch, "")
        if exch == "MCX":
            units = multipliers.get(name, lot)
        elif exch == "CDS":
            units = lot * 1000.0
        else:
            units = lot
        out.append({"key": key(r), "token": str(r["token"]), "symbol": _label(name, strike, option, expiry), "name": name, "segment": segment, "exchange": exch,
                    "type": option, "underlying": name, "underlying_key": under or "", "underlying_type": under_type, "expiry": expiry, "strike": strike,
                    "lot_size": lot, "units_per_lot": units, "tick": tick})
    return pd.DataFrame(out, columns=COLUMNS)


def refresh(broker: str = "upstox", transport=None) -> Dict[str, Any]:
    """Download the broker's latest instrument file, save it, then delete the previous one."""
    label, url = SOURCES[_check(broker)]
    try:
        with httpx.Client(timeout=180.0, transport=transport, follow_redirects=True) as client:
            response = client.get(url)
        response.raise_for_status()
        rows = json.loads(gzip.decompress(response.content) if broker == "upstox" else response.content)
    except (httpx.HTTPError, ValueError, OSError) as exc:
        raise InstrumentFileError(f"The {label} instrument file could not be downloaded: {type(exc).__name__}") from None
    if not isinstance(rows, list):
        raise InstrumentFileError(f"The {label} instrument file has an unexpected format")
    frame = condense(rows) if broker == "upstox" else condense_angel(rows)
    if frame.empty:
        raise InstrumentFileError(f"The {label} instrument file has no tradable instruments")
    stamp = datetime.now(IST).replace(tzinfo=None)
    name = f"instruments_{broker}_{stamp:%Y%m%d_%H%M%S}.parquet"
    folder = cache_dir()
    frame.to_parquet(folder / name, index=False)
    meta = {"file": name, "downloaded_at": stamp.isoformat(timespec="seconds"), "rows": int(len(frame)), "source_rows": len(rows), "broker": broker, "tick_unit": "rupee"}
    _meta_path(broker).write_text(json.dumps(meta), encoding="utf-8")
    removed = 0
    previous = [p for p in folder.glob(f"instruments_{broker}_*.parquet") if p.name != name]
    if broker == "upstox":
        previous += [p for p in (folder / "upstox_instruments.parquet", folder / "upstox_instruments.json") if p.exists()]
    for old in previous:
        try:
            old.unlink()
            removed += 1
        except OSError:
            pass                      # still open elsewhere; the next refresh removes it
    with _lock:
        _cache.pop(broker, None)
    return {**status(broker), "removed_files": removed}


def status(broker: str = "upstox") -> Dict[str, Any]:
    label = SOURCES[_check(broker)][0]
    meta, path = _meta(broker), _data_path(broker)
    if not meta or path is None:
        return {"broker": broker, "label": label, "ready": False, "rows": 0, "downloaded_at": None, "file": None, "segments": []}
    segments = [s for s in SEGMENT_LABELS if s in set(_frame(broker)["segment"].unique().tolist())]
    return {"broker": broker, "label": label, "ready": True, "rows": meta.get("rows", 0), "downloaded_at": meta.get("downloaded_at"), "file": meta.get("file"),
            "segments": [{"id": s, "label": SEGMENT_LABELS[s]} for s in segments]}


def _frame(broker: str = "upstox") -> pd.DataFrame:
    path = _data_path(broker)
    if path is None:
        raise InstrumentFileError(f"Download the {SOURCES[broker][0]} instrument file first")
    with _lock:
        cached = _cache.get(broker)
        if cached is None or cached["file"] != path.name:
            frame = pd.read_parquet(path)
            if broker == "upstox" and (_meta(broker) or {}).get("tick_unit") != "rupee":
                frame["tick"] = frame["tick"] / 100.0      # saved before ticks were converted from paise
            frame["_text"] = (frame["symbol"] + " " + frame["name"]).str.upper()
            cached = {"file": path.name, "frame": frame}
            _cache[broker] = cached
        return cached["frame"]


def _public(frame: pd.DataFrame) -> List[Dict[str, Any]]:
    return frame[COLUMNS].to_dict("records")


def search(text: str = "", segment: str = "", kind: str = "", expiry: str = "", limit: int = 60, today: Optional[str] = None, broker: str = "upstox") -> Dict[str, Any]:
    """Instruments whose trading symbol or name holds every word typed, nearest expiry first."""
    frame = _frame(broker)
    today = today or date.today().isoformat()
    words = [w for w in str(text).upper().split() if w]
    mask = (frame["expiry"] == "") | (frame["expiry"] >= today)
    if segment:
        mask &= frame["segment"] == segment
    if kind:
        mask &= frame["type"] == kind
    if expiry:
        mask &= frame["expiry"] == expiry
    for word in words:
        mask &= frame["_text"].str.contains(word, regex=False)
    found = frame[mask]
    if words:
        exact = (found["underlying"] == words[0]) | (found["symbol"].str.upper() == words[0])
        found = found.assign(_rank=(~exact).astype(int))
    else:
        found = found.assign(_rank=0)
    found = found.assign(_expiry=found["expiry"].replace("", "0000")).sort_values(["_rank", "_expiry", "underlying", "strike", "type"])
    expiries = sorted(e for e in found["expiry"].unique().tolist() if e)[:40]
    return {"total": int(len(found)), "results": _public(found.head(max(1, min(int(limit), 200)))), "expiries": expiries}


def lookup(keys: Iterable[str], broker: str = "upstox") -> Dict[str, Dict[str, Any]]:
    frame = _frame(broker)
    wanted = list(dict.fromkeys(keys))
    found = frame[frame["key"].isin(wanted)]
    return {row["key"]: row for row in _public(found)}


def symbols(segment: str, broker: str = "upstox") -> List[Dict[str, Any]]:
    """Underlyings of a derivatives segment (indices first), or the stocks of an equity segment."""
    frame = _frame(broker)
    rows = frame[frame["segment"] == segment]
    if rows.empty:
        return []
    today = date.today().isoformat()
    rows = rows[(rows["expiry"] == "") | (rows["expiry"] >= today)]
    out = []
    for underlying, group in rows.groupby("underlying", sort=False):
        kinds = sorted(group["type"].unique().tolist(), key=["CE", "PE", "FUT", "EQ"].index)
        out.append({"symbol": underlying, "index": bool((group["underlying_type"] == "INDEX").any()), "types": kinds,
                    "units_per_lot": float(group["units_per_lot"].iloc[0])})
    out.sort(key=lambda x: (not x["index"], x["symbol"]))
    return out


def contracts(segment: str, underlying: str, kind: str = "", expiry: str = "", broker: str = "upstox") -> Dict[str, Any]:
    """Expiries of one underlying and type, and every strike (or the future, or the stock) of the chosen expiry."""
    frame = _frame(broker)
    today = date.today().isoformat()
    rows = frame[(frame["segment"] == segment) & (frame["underlying"] == underlying.upper()) & ((frame["expiry"] == "") | (frame["expiry"] >= today))]
    if kind:
        rows = rows[rows["type"] == kind]
    if rows.empty:
        raise InstrumentFileError(f"No {kind or 'contracts'} for {underlying} in {SEGMENT_LABELS.get(segment, segment)}")
    expiries = sorted(e for e in rows["expiry"].unique().tolist() if e)
    chosen = expiry if expiry in expiries else (expiries[0] if expiries else "")
    picked = rows[rows["expiry"] == chosen].sort_values(["strike", "type"])
    return {"segment": segment, "underlying": underlying.upper(), "type": kind, "expiries": expiries, "expiry": chosen,
            "underlying_key": str(picked["underlying_key"].iloc[0]), "rows": _public(picked)}

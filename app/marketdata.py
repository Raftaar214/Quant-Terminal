"""Candle data: discovery, preparation, validation and fast loading.

Files dropped in data/options and data/spot are normalised once into runtime/cache, split by
expiry. A backtest then reads only the expiries it needs. Nothing here creates prices: when the
files are missing, preflight() raises DataNotFound and the backtest stops.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
from collections import defaultdict
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import duckdb
import numpy as np
import pyarrow.parquet as pq

from .config import cache_dir, data_dir, instruments, last_bar
from .strategy_spec import from_minutes, to_minutes

MANIFEST_VERSION = 1
SUFFIXES = {".parquet", ".csv"}
TS_NAMES = ("ts", "timestamp", "datetime", "date_time", "time_stamp")
OPTION_ALIASES = {
    "expiry": ("expiry", "expiry_date", "expirydate", "exp", "expiry_dt"),
    "strike": ("strike", "strike_price", "strikeprice"),
    "opt_type": ("opt_type", "option_type", "optiontype", "opt", "right", "cp", "instrument_type"),
    "open": ("open", "o"), "high": ("high", "h"), "low": ("low", "l"), "close": ("close", "c", "ltp"),
    "volume": ("volume", "vol"), "oi": ("oi", "open_interest", "openinterest"), "delta": ("delta",),
}
SPOT_ALIASES = {
    "open": ("open", "o"), "high": ("high", "h"), "low": ("low", "l"),
    "close": ("close", "c", "spot", "ltp", "price"),
}
TEXT_TS_FORMATS = "['%Y-%m-%d %H:%M:%S','%Y-%m-%d %H:%M','%d-%m-%Y %H:%M:%S','%d-%m-%Y %H:%M','%d/%m/%Y %H:%M:%S','%d/%m/%Y %H:%M','%Y%m%d %H:%M:%S','%Y%m%d %H:%M']"
TEXT_DATE_FORMATS = "['%Y-%m-%d','%d-%m-%Y','%d/%m/%Y','%d%b%Y','%d-%b-%Y','%d-%b-%y','%d%b%y','%Y%m%d']"
_prepare_lock = threading.Lock()


class DataNotFound(Exception):
    """Required candle data is missing, so the process must stop."""

    def __init__(self, message: str, missing: Optional[List[str]] = None):
        super().__init__(message)
        self.message = message
        self.missing = missing or []


def _sql_text(value: str) -> str:
    return "'" + str(value).replace("\\", "/").replace("'", "''") + "'"


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def symbol_in_path(path: Path, root: Path) -> Optional[str]:
    tokens = re.split(r"[^A-Z0-9]+", str(path.relative_to(root)).upper())
    for symbol in instruments():
        if symbol in tokens:
            return symbol
    return None


def discover(kind: str) -> Tuple[Dict[str, List[Path]], List[str]]:
    """Files per symbol for data/<kind>, plus files whose symbol could not be identified."""
    root = data_dir() / kind
    found: Dict[str, List[Path]] = defaultdict(list)
    unassigned: List[str] = []
    if not root.exists():
        return found, unassigned
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix.lower() in SUFFIXES:
            symbol = symbol_in_path(path, root)
            if symbol:
                found[symbol].append(path)
            else:
                unassigned.append(str(path.relative_to(data_dir())))
    return found, unassigned


def fingerprint(files: Iterable[Path]) -> str:
    digest = hashlib.sha1()
    for path in sorted(files):
        stat = path.stat()
        digest.update(f"{path}|{stat.st_size}|{stat.st_mtime_ns}\n".encode("utf-8"))
    return digest.hexdigest()


def _reader(paths: Sequence[Path]) -> str:
    listing = "[" + ",".join(_sql_text(str(p)) for p in paths) + "]"
    if paths[0].suffix.lower() == ".parquet":
        return f"read_parquet({listing}, union_by_name=true)"
    return f"read_csv({listing}, union_by_name=true, header=true, sample_size=20000, ignore_errors=true)"


def _describe(con, path: Path) -> Dict[str, str]:
    rows = con.execute(f"DESCRIBE SELECT * FROM {_reader([path])}").fetchall()
    return {str(row[0]).strip().lower(): (str(row[0]), str(row[1]).upper()) for row in rows}


def _pick(columns: Dict[str, Tuple[str, str]], names: Sequence[str]) -> Optional[Tuple[str, str]]:
    for name in names:
        if name in columns:
            return columns[name]
    return None


def _ts_expression(columns: Dict[str, Tuple[str, str]]) -> Optional[str]:
    picked = _pick(columns, TS_NAMES)
    if picked is None and "date" in columns and "time" in columns:
        text = f"CAST({_ident(columns['date'][0])} AS VARCHAR) || ' ' || CAST({_ident(columns['time'][0])} AS VARCHAR)"
        return f"COALESCE(TRY_CAST({text} AS TIMESTAMP), try_strptime({text}, {TEXT_TS_FORMATS}))"
    if picked is None:
        picked = _pick(columns, ("date", "time"))
    if picked is None:
        return None
    name, kind = _ident(picked[0]), picked[1]
    if "WITH TIME ZONE" in kind:
        return f"make_timestamp(epoch_us({name}) + 19800000000)"
    if kind.startswith("TIMESTAMP") or kind == "DATE":
        return f"CAST({name} AS TIMESTAMP)"
    if kind == "VARCHAR":
        return f"COALESCE(TRY_CAST({name} AS TIMESTAMP), try_strptime({name}, {TEXT_TS_FORMATS}))"
    return None


def _date_expression(column: Tuple[str, str]) -> str:
    name, kind = _ident(column[0]), column[1]
    if kind.startswith("TIMESTAMP") or kind == "DATE":
        return f"CAST({name} AS DATE)"
    text = f"CAST({name} AS VARCHAR)"
    return f"COALESCE(TRY_CAST({text} AS DATE), CAST(try_strptime({text}, {TEXT_DATE_FORMATS}) AS DATE))"


def _num(columns, names, cast: str = "DOUBLE") -> str:
    picked = _pick(columns, names)
    return f"TRY_CAST({_ident(picked[0])} AS {cast})" if picked else f"CAST(NULL AS {cast})"


def _option_select(columns, paths) -> Tuple[Optional[str], List[str]]:
    ts = _ts_expression(columns)
    missing = [] if ts else ["timestamp"]
    for field in ("expiry", "strike", "opt_type", "open", "high", "low", "close"):
        if _pick(columns, OPTION_ALIASES[field]) is None:
            missing.append(field)
    if missing:
        return None, missing
    kind = _ident(_pick(columns, OPTION_ALIASES["opt_type"])[0])
    side = (f"CASE WHEN upper(trim(CAST({kind} AS VARCHAR))) IN ('CE','C','CALL') THEN 'CE' "
            f"WHEN upper(trim(CAST({kind} AS VARCHAR))) IN ('PE','P','PUT') THEN 'PE' END")
    sql = (f"SELECT {ts} AS ts, {_date_expression(_pick(columns, OPTION_ALIASES['expiry']))} AS expiry, "
           f"{_num(columns, OPTION_ALIASES['strike'])} AS strike, {side} AS opt_type, "
           f"{_num(columns, OPTION_ALIASES['open'])} AS open, {_num(columns, OPTION_ALIASES['high'])} AS high, "
           f"{_num(columns, OPTION_ALIASES['low'])} AS low, {_num(columns, OPTION_ALIASES['close'])} AS close, "
           f"{_num(columns, OPTION_ALIASES['volume'])} AS volume, {_num(columns, OPTION_ALIASES['oi'])} AS oi, "
           f"{_num(columns, OPTION_ALIASES['delta'])} AS delta FROM {_reader(paths)}")
    return sql, []


def _spot_select(columns, paths) -> Tuple[Optional[str], List[str]]:
    ts = _ts_expression(columns)
    close = _pick(columns, SPOT_ALIASES["close"])
    missing = ([] if ts else ["timestamp"]) + ([] if close else ["close"])
    if missing:
        return None, missing
    return (f"SELECT {ts} AS ts, {_num(columns, SPOT_ALIASES['open'])} AS open, {_num(columns, SPOT_ALIASES['high'])} AS high, "
            f"{_num(columns, SPOT_ALIASES['low'])} AS low, {_num(columns, SPOT_ALIASES['close'])} AS close FROM {_reader(paths)}"), []


def _grouped_selects(con, files: List[Path], builder, issues: List[dict]) -> List[str]:
    groups: Dict[tuple, List[Path]] = defaultdict(list)
    columns_of: Dict[tuple, dict] = {}
    for path in files:
        try:
            columns = _describe(con, path)
        except duckdb.Error as exc:
            issues.append(_issue("error", "unreadable_file", f"Cannot read {path.name}: {exc}", 1))
            continue
        key = (path.suffix.lower(), tuple(sorted((k, v[0], v[1]) for k, v in columns.items())))
        groups[key].append(path)
        columns_of[key] = columns
    selects = []
    for key, paths in groups.items():
        sql, missing = builder(columns_of[key], paths)
        if sql is None:
            issues.append(_issue("error", "missing_columns",
                                 f"{paths[0].name} and {len(paths) - 1} similar file(s) are missing: {', '.join(missing)}", len(paths)))
        else:
            selects.append(sql)
    return selects


def _issue(level: str, code: str, message: str, count: int = 0) -> dict:
    return {"level": level, "code": code, "message": message, "count": int(count)}


def symbol_dir(symbol: str) -> Path:
    return cache_dir() / symbol


def load_manifest(symbol: str) -> Optional[dict]:
    path = symbol_dir(symbol) / "manifest.json"
    if not path.exists():
        return None
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    return manifest if manifest.get("version") == MANIFEST_VERSION else None


def _last_bar(symbol: str, day: str) -> str:
    return last_bar(symbol, day)


def _open_labels(symbol: str) -> Tuple[str, str]:
    """The first bar label and the label one minute later, to spot files labelled by bar end."""
    first = to_minutes(instruments()[symbol]["session_open"])
    return from_minutes(first), from_minutes(first + 1)


def _validate_options(con, symbol: str, target: Path, issues: List[dict], progress) -> Tuple[List[dict], bool, int, set]:
    expiries, totals = [], defaultdict(int)
    opening, after = _open_labels(symbol)
    has_delta = False
    has_0915 = has_0916 = 0
    all_days: set = set()
    folders = sorted((target / "options").glob("expiry=*"))
    for number, folder in enumerate(folders, 1):
        expiry = folder.name.split("=", 1)[1]
        files = _sql_text(str(folder / "*.parquet"))
        row = con.execute(f"""
            SELECT count(*), count(DISTINCT (ts, opt_type, strike)), min(ts), max(ts),
              count(*) FILTER (WHERE NOT (open > 0 AND high > 0 AND low > 0 AND close > 0)
                     OR open IS NULL OR high IS NULL OR low IS NULL OR close IS NULL),
              count(*) FILTER (WHERE high < greatest(open, close, low) OR low > least(open, close, high)),
              count(*) FILTER (WHERE CAST(ts AS DATE) > DATE {_sql_text(expiry)}),
              count(*) FILTER (WHERE second(ts) <> 0),
              count(delta), count(*) FILTER (WHERE strftime(ts, '%H:%M') = '{opening}'),
              count(*) FILTER (WHERE strftime(ts, '%H:%M') = '{after}')
            FROM read_parquet({files})""").fetchone()
        rows, distinct, first, last, nonpositive, bad_ohlc, after_expiry, sub_minute, deltas, at_0915, at_0916 = row
        days = [str(r[0]) for r in con.execute(
            f"SELECT DISTINCT CAST(ts AS DATE) FROM read_parquet({files}) ORDER BY 1").fetchall()]
        all_days.update(days)
        has_delta = has_delta or deltas > 0
        has_0915 += at_0915
        has_0916 += at_0916
        for key, value in (("duplicates", rows - distinct), ("nonpositive", nonpositive), ("bad_ohlc", bad_ohlc),
                           ("after_expiry", after_expiry), ("sub_minute", sub_minute), ("rows", rows)):
            totals[key] += value
        expiries.append({"expiry": expiry, "rows": rows, "first_ts": str(first), "last_ts": str(last),
                         "days": days, "has_expiry_day": expiry in days})
        if progress:
            progress(f"Checking {symbol} expiry {number} of {len(folders)}")
    labels = {
        "duplicates": ("warning", "Duplicate option bars found. The last bar for each minute is used."),
        "nonpositive": ("warning", "Option bars with missing or non-positive prices are ignored."),
        "bad_ohlc": ("warning", "Option bars with inconsistent high and low are ignored."),
        "after_expiry": ("warning", "Option bars dated after their expiry are ignored."),
    }
    for key, (level, message) in labels.items():
        if totals[key]:
            issues.append(_issue(level, key, message, totals[key]))
    if totals["sub_minute"]:
        issues.append(_issue("error", "not_one_minute", "Option timestamps contain seconds. Provide 1-minute candles.", totals["sub_minute"]))
    truncated = [e["expiry"] for e in expiries if not e["has_expiry_day"]]
    if truncated:
        issues.append(_issue("warning", "expiry_day_missing",
                             f"No bars on expiry day for {', '.join(truncated[:8])}{' and more' if len(truncated) > 8 else ''}. "
                             "Positions there close at the last available bar and are flagged.", len(truncated)))
    shift = 1 if has_0915 == 0 and has_0916 > 0 else 0
    if shift:
        issues.append(_issue("warning", "bar_end_labels", "Option bars look labelled by bar end (first bar one minute after the open). They are shifted back 1 minute."))
    return expiries, has_delta, shift, all_days


def _validate_spot(con, symbol: str, target: Path, issues: List[dict]) -> Tuple[dict, int]:
    file = _sql_text(str(target / "spot.parquet"))
    opening, after = _open_labels(symbol)
    rows, distinct, first, last, bad, sub_minute, at_0915, at_0916 = con.execute(f"""
        SELECT count(*), count(DISTINCT ts), min(ts), max(ts),
               count(*) FILTER (WHERE close IS NULL OR close <= 0), count(*) FILTER (WHERE second(ts) <> 0),
               count(*) FILTER (WHERE strftime(ts, '%H:%M') = '{opening}'), count(*) FILTER (WHERE strftime(ts, '%H:%M') = '{after}')
        FROM read_parquet({file})""").fetchone()
    days = [str(r[0]) for r in con.execute(f"SELECT DISTINCT CAST(ts AS DATE) FROM read_parquet({file}) ORDER BY 1").fetchall()]
    if rows - distinct:
        issues.append(_issue("warning", "spot_duplicates", "Duplicate spot bars found. The last bar for each minute is used.", rows - distinct))
    if bad:
        issues.append(_issue("warning", "spot_bad_prices", "Spot bars with missing or non-positive close are ignored.", bad))
    if sub_minute:
        issues.append(_issue("error", "spot_not_one_minute", "Spot timestamps contain seconds. Provide 1-minute candles.", sub_minute))
    shift = 1 if at_0915 == 0 and at_0916 > 0 else 0
    if shift:
        issues.append(_issue("warning", "spot_bar_end_labels", "Spot bars look labelled by bar end (first bar one minute after the open). They are shifted back 1 minute."))
    return {"rows": rows, "first_ts": str(first), "last_ts": str(last), "days": days}, shift


def prepare_symbol(symbol: str, progress: Optional[Callable[[str], None]] = None, force: bool = False) -> dict:
    """Normalise and validate one symbol. Reuses the cache while the source files are unchanged."""
    option_files = discover("options")[0].get(symbol, [])
    spot_files = discover("spot")[0].get(symbol, [])
    future_files = discover("futures")[0].get(symbol, [])
    missing = []
    if not option_files:
        missing.append(f"{symbol} option candles in data/options")
    if not spot_files:
        missing.append(f"{symbol} spot candles in data/spot")
    if missing:
        raise DataNotFound("Data not found", missing)

    stamp = fingerprint(option_files + spot_files + future_files)
    with _prepare_lock:
        current = load_manifest(symbol)
        if current and current.get("fingerprint") == stamp and not force:
            return current

        final = symbol_dir(symbol)
        target = final.with_name(f".{symbol}.building")
        shutil.rmtree(target, ignore_errors=True)
        (target / "options").mkdir(parents=True)
        issues: List[dict] = []
        con = duckdb.connect()
        temp = cache_dir() / ".duckdb_tmp"
        temp.mkdir(exist_ok=True)
        con.execute(f"SET temp_directory={_sql_text(str(temp))}")
        try:
            if progress:
                progress(f"Reading {symbol} option files")
            selects = _grouped_selects(con, option_files, _option_select, issues)
            spot_selects = _grouped_selects(con, spot_files, _spot_select, issues)
            blocking = [i["message"] for i in issues if i["level"] == "error"]
            if not selects or not spot_selects or blocking:
                raise DataNotFound("Data not found", blocking or [f"{symbol}: no readable candle files"])

            union = " UNION ALL ".join(f"({sql})" for sql in selects)
            total, usable = con.execute(f"""SELECT count(*), count(*) FILTER (WHERE ts IS NOT NULL AND expiry IS NOT NULL
                                            AND strike IS NOT NULL AND opt_type IS NOT NULL) FROM ({union})""").fetchone()
            if usable == 0:
                raise DataNotFound("Data not found", [f"{symbol}: option files contain no usable rows"])
            if total - usable:
                issues.append(_issue("warning", "unusable_rows", "Option rows without a valid time, expiry, strike or CE/PE were dropped.", total - usable))
            con.execute(f"""COPY (SELECT * FROM ({union}) WHERE ts IS NOT NULL AND expiry IS NOT NULL
                            AND strike IS NOT NULL AND opt_type IS NOT NULL)
                            TO {_sql_text(str(target / 'options'))} (FORMAT PARQUET, PARTITION_BY (expiry), COMPRESSION ZSTD, OVERWRITE_OR_IGNORE)""")
            spot_union = " UNION ALL ".join(f"({sql})" for sql in spot_selects)
            con.execute(f"""COPY (SELECT * FROM ({spot_union}) WHERE ts IS NOT NULL ORDER BY ts)
                            TO {_sql_text(str(target / 'spot.parquet'))} (FORMAT PARQUET, COMPRESSION ZSTD)""")
            future_selects = _grouped_selects(con, future_files, _spot_select, issues) if future_files else []
            if future_selects:
                future_union = " UNION ALL ".join(f"({sql})" for sql in future_selects)
                con.execute(f"""COPY (SELECT * FROM ({future_union}) WHERE ts IS NOT NULL ORDER BY ts)
                                TO {_sql_text(str(target / 'futures.parquet'))} (FORMAT PARQUET, COMPRESSION ZSTD)""")

            spot, spot_shift = _validate_spot(con, symbol, target, issues)
            if spot["rows"] == 0:
                raise DataNotFound("Data not found", [f"{symbol}: spot files contain no usable rows"])
            expiries, has_delta, option_shift, option_days = _validate_options(con, symbol, target, issues, progress)
        except duckdb.Error as exc:
            raise DataNotFound("Data not found", [f"{symbol}: could not read candle files: {exc}"]) from exc
        finally:
            con.close()

        trading_days = sorted(option_days & set(spot["days"]))
        no_spot = sorted(option_days - set(spot["days"]))
        if no_spot:
            issues.append(_issue("warning", "days_without_spot", f"{len(no_spot)} option day(s) have no spot data and are skipped, for example {no_spot[0]}.", len(no_spot)))
        if not trading_days:
            issues.append(_issue("error", "no_common_days", "Option and spot files share no trading days."))
        manifest = {
            "version": MANIFEST_VERSION, "symbol": symbol, "fingerprint": stamp,
            "option_files": len(option_files), "spot_files": len(spot_files),
            "option_rows": sum(e["rows"] for e in expiries), "expiries": expiries, "spot": spot,
            "trading_days": trading_days, "has_delta": has_delta, "has_futures": bool(future_selects),
            "option_shift_min": option_shift, "spot_shift_min": spot_shift, "issues": issues,
            "status": "error" if any(i["level"] == "error" for i in issues) else ("warning" if issues else "ok"),
        }
        (target / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        shutil.rmtree(final, ignore_errors=True)
        os.replace(target, final)
        return manifest


def catalog() -> dict:
    """What is available right now, for the Data page."""
    options, bad_options = discover("options")
    spot, bad_spot = discover("spot")
    futures, bad_futures = discover("futures")
    items = []
    for symbol in instruments():
        option_files, spot_files, future_files = options.get(symbol, []), spot.get(symbol, []), futures.get(symbol, [])
        manifest = load_manifest(symbol)
        current = bool(manifest and option_files and spot_files and manifest["fingerprint"] == fingerprint(option_files + spot_files + future_files))
        item = {"symbol": symbol, "label": instruments()[symbol].get("label", symbol), "exchange": instruments()[symbol]["exchange"], "option_files": len(option_files), "spot_files": len(spot_files), "future_files": len(future_files),
                "prepared": current, "status": "not_found"}
        if option_files and spot_files:
            item["status"] = manifest["status"] if current else "not_prepared"
        if current:
            days = manifest["trading_days"]
            item.update(option_rows=manifest["option_rows"], expiries=len(manifest["expiries"]),
                        first_day=days[0] if days else None, last_day=days[-1] if days else None,
                        trading_days=len(days), issues=manifest["issues"], has_delta=manifest["has_delta"])
        items.append(item)
    return {"data_dir": str(data_dir()), "symbols": items, "unassigned_files": bad_options + bad_spot + bad_futures,
            "any_data": any(i["option_files"] and i["spot_files"] for i in items)}


def preflight(symbols: Sequence[str], date_from: str, date_to: str, progress=None) -> Dict[str, dict]:
    """Prepare every symbol or raise DataNotFound naming exactly what is missing."""
    missing: List[str] = []
    manifests: Dict[str, dict] = {}
    for symbol in symbols:
        try:
            manifest = prepare_symbol(symbol, progress)
        except DataNotFound as exc:
            missing.extend(exc.missing)
            continue
        blocking = [i["message"] for i in manifest["issues"] if i["level"] == "error"]
        days = [d for d in manifest["trading_days"] if date_from <= d <= date_to]
        if blocking:
            missing.extend(f"{symbol}: {message}" for message in blocking)
        elif not days:
            have = manifest["trading_days"]
            span = f"{have[0]} to {have[-1]}" if have else "no days"
            missing.append(f"{symbol}: no candles between {date_from} and {date_to} (available: {span})")
        manifests[symbol] = manifest
    if missing:
        raise DataNotFound("Data not found", missing)
    return manifests


def session_minutes(symbol: str, day: str) -> Tuple[int, int]:
    """(first, last) minute of day for regular session bars."""
    return to_minutes(instruments()[symbol]["session_open"]), to_minutes(_last_bar(symbol, day))


def read_options(symbol: str, expiry: str, manifest: dict, first_day: str, last_day: str, with_delta: bool):
    folder = symbol_dir(symbol) / "options" / f"expiry={expiry}"
    columns = ["ts", "strike", "opt_type", "open", "high", "low", "close"] + (["delta"] if with_delta else [])
    start, end = np.datetime64(first_day, "us"), np.datetime64(last_day, "us") + np.timedelta64(1, "D")
    shift = np.timedelta64(int(manifest.get("option_shift_min", 0)), "m")
    table = pq.ParquetDataset(str(folder), filters=[("ts", ">=", (start + shift).item()), ("ts", "<", (end + shift).item())], partitioning=None).read(columns=columns)
    out = {name: table.column(name).to_numpy(zero_copy_only=False) for name in columns}
    out["ts"] = out["ts"].astype("datetime64[m]") - shift
    return out


def _read_index(path: Path, shift_minutes: int, first_day: str, last_day: str) -> Dict[str, np.ndarray]:
    start, end = np.datetime64(first_day, "us"), np.datetime64(last_day, "us") + np.timedelta64(1, "D")
    shift = np.timedelta64(int(shift_minutes), "m")
    table = pq.read_table(path, columns=["ts", "open", "high", "low", "close"],
                          filters=[("ts", ">=", (start + shift).item()), ("ts", "<", (end + shift).item())])
    out = {name: table.column(name).to_numpy(zero_copy_only=False).astype(float) for name in ("open", "high", "low", "close")}
    out["ts"] = table.column("ts").to_numpy(zero_copy_only=False).astype("datetime64[m]") - shift
    return out


def read_spot(symbol: str, manifest: dict, first_day: str, last_day: str) -> Dict[str, np.ndarray]:
    return _read_index(symbol_dir(symbol) / "spot.parquet", manifest.get("spot_shift_min", 0), first_day, last_day)


def read_futures(symbol: str, manifest: dict, first_day: str, last_day: str) -> Optional[Dict[str, np.ndarray]]:
    if not manifest.get("has_futures"):
        return None
    return _read_index(symbol_dir(symbol) / "futures.parquet", manifest.get("spot_shift_min", 0), first_day, last_day)

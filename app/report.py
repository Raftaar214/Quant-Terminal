"""Backtest and forward test reports: an Excel workbook and a single-file HTML page with the same figures.

Sheets: Summary (run, every metric, equity / monthly ROI / daily return charts), Daily, Trades, Legs, Monthly, Weekly, Yearly,
Parameters, plus any extra tables (skipped entries, open positions).
"""
from __future__ import annotations

import io
import math
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd
from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.cell import WriteOnlyCell
from openpyxl.utils import get_column_letter

from .report_data import METRIC_ROWS, ReportData, flatten, prepare
from .report_html import build_html

HEADER_FILL = PatternFill("solid", fgColor="2A78D6")
HEADER_FONT = Font(bold=True, color="FFFFFF")
INR = '"₹"#,##,##0;[Red]-"₹"#,##,##0'
PCT = '0.00"%";[Red]-0.00"%"'
RATIO = '0.00;[Red]-0.00'
DATE = "yyyy-mm-dd"
STAMP = "yyyy-mm-dd hh:mm"
FORMATS = {"inr": INR, "pct": PCT, "ratio": RATIO, "int": "#,##0"}


def _date(value: Any) -> Any:
    if value is None or (isinstance(value, float) and math.isnan(value)) or value == "":
        return None
    text = str(value)
    try:
        return datetime.fromisoformat(text.replace("T", " ")[:19]) if len(text) > 10 else datetime.fromisoformat(text[:10])
    except ValueError:
        return text


def _plain(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    return value


def _cell(sheet, value: Any, fmt: Optional[str] = None, font: Optional[Font] = None, fill: Optional[PatternFill] = None, wrap: bool = False):
    cell = WriteOnlyCell(sheet, value=value)
    if fmt:
        cell.number_format = fmt
    if font:
        cell.font = font
    if fill:
        cell.fill = fill
    if wrap:
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    return cell


def _sheet(book: Workbook, title: str, frame: pd.DataFrame, formats: Dict[str, str], widths: Optional[Dict[str, int]] = None) -> Any:
    """A table with a blue header row, filters, a frozen header and number formats by column (streamed, so large tables are fast)."""
    sheet = book.create_sheet(title)
    columns = list(frame.columns)
    for col, name in enumerate(columns, 1):
        letter = get_column_letter(col)
        if widths and name in widths:
            sheet.column_dimensions[letter].width = widths[name]
        else:
            sheet.column_dimensions[letter].width = 17 if formats.get(name) == STAMP else max(11, min(len(str(name)) + 3, 24))
    sheet.freeze_panes = "A2"
    if columns:
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{max(1, len(frame) + 1)}"
    sheet.append([_cell(sheet, str(name), font=HEADER_FONT, fill=HEADER_FILL) for name in columns])
    stamps = [formats.get(name) in (DATE, STAMP) for name in columns]
    fmts = [formats.get(name) for name in columns]
    for values in frame.itertuples(index=False):
        row = []
        for value, is_stamp, fmt in zip(values, stamps, fmts):
            value = _date(value) if is_stamp else _plain(value)
            row.append(_cell(sheet, value, fmt) if fmt and value is not None else value)
        sheet.append(row)
    return sheet


def _chart(kind, title: str, sheet_title: str, column: int, rows: int, y_format: str):
    chart = kind()
    chart.title, chart.height, chart.width, chart.legend = title, 7.5, 15, None
    chart.y_axis.numFmt = y_format
    ref = lambda col, first: Reference(range_string=f"'{sheet_title}'!${get_column_letter(col)}${first}:${get_column_letter(col)}${rows + 1}")
    chart.add_data(ref(column, 1), titles_from_data=True)
    chart.set_categories(ref(1, 2))
    chart.x_axis.delete = False
    chart.y_axis.delete = False
    return chart


def write_excel(r: ReportData) -> bytes:
    book = Workbook(write_only=True)
    summary = book.create_sheet("Summary")
    summary.column_dimensions["A"].width, summary.column_dimensions["B"].width = 30, 34
    summary.append([_cell(summary, r.kind, font=Font(bold=True, size=14))])
    summary.append([])
    for label, value in [("Strategy", r.title), ("Period", r.period)] + r.info + [("Generated", r.generated)]:
        summary.append([label, _cell(summary, value, wrap=True)])
    summary.append([])
    summary.append([_cell(summary, "Metric", font=HEADER_FONT, fill=HEADER_FILL), _cell(summary, "Value", font=HEADER_FONT, fill=HEADER_FILL)])
    for key, label, kind in METRIC_ROWS:
        if key in r.metrics:
            summary.append([label, _cell(summary, _plain(r.metrics.get(key)), FORMATS[kind])])
    d = r.days
    if len(d):
        summary.add_chart(_chart(LineChart, "Equity", "Daily", 9, len(d), "#,##0"), "D2")
        summary.add_chart(_chart(BarChart, "Daily return %", "Daily", 12, len(d), "0.00"), "D34")
    if len(r.monthly):
        summary.add_chart(_chart(BarChart, "Monthly ROI %", "Monthly", 6, len(r.monthly), "0.00"), "D18")

    daily = pd.DataFrame({"date": d["date"], "expiry": d["expiry"], "dte": d["dte"], "entries": d["entries"], "pnl": d["pnl"], "limit_hit": d["limit_hit"].astype(bool),
                          "capital": d["capital"], "cumulative": d["cumulative"], "equity": d["equity"], "drawdown": d["drawdown"],
                          "drawdown_pct": d["drawdown_pct"], "roi_pct": d["roi_pct"], "intraday_max_dd": d["intraday_max_dd"], "worst_pct": d["worst_pct"]})
    _sheet(book, "Daily", daily, {"date": DATE, "expiry": DATE, "pnl": INR, "capital": INR, "cumulative": INR, "equity": INR, "drawdown": INR,
                                  "drawdown_pct": PCT, "roi_pct": PCT, "intraday_max_dd": INR, "worst_pct": PCT})
    t = r.trades
    trades = pd.DataFrame({"entry_id": t["entry_id"], "date": t["date"], "signal_ts": t["signal_ts"], "fill_ts": t["fill_ts"], "expiry": t["expiry"],
                           "legs": t["legs"], "net_credit": t["net_credit"], "exit_ts": t["exit_ts"], "exit_reason": t["exit_reason"], "gross_pnl": t["gross_pnl"],
                           "costs": t["costs"], "net_pnl": t["net_pnl"], "flags": t["flags"], "symbol": t["symbol"],
                           "structure": [None if s is None or (isinstance(s, float) and math.isnan(s)) else int(s) + 1 for s in t["structure"]]})
    _sheet(book, "Trades", trades, {"date": DATE, "signal_ts": STAMP, "fill_ts": STAMP, "expiry": DATE, "exit_ts": STAMP, "net_credit": INR,
                                    "gross_pnl": INR, "costs": INR, "net_pnl": INR}, widths={"legs": 70})
    lg = r.legs
    if len(lg):
        legs = pd.DataFrame({"entry_id": lg["entry_id"], "date": lg.get("date"), "action": lg["action"], "type": lg["type"], "strike": lg["strike"], "qty": lg["qty"],
                             "entry_price": lg["entry_price"], "exit_price": lg["exit_price"], "exit_ts": lg["exit_ts"], "exit_reason": lg["reason"]})
    else:
        legs = pd.DataFrame(columns=["entry_id", "date", "action", "type", "strike", "qty", "entry_price", "exit_price", "exit_ts", "exit_reason"])
    _sheet(book, "Legs", legs, {"date": DATE, "exit_ts": STAMP, "entry_price": "0.00", "exit_price": "0.00"})
    periods = {"pnl": INR, "win_rate": '0.00"%"', "roi_pct": PCT}
    _sheet(book, "Monthly", r.monthly, periods)
    _sheet(book, "Weekly", r.weekly, periods)
    _sheet(book, "Yearly", r.yearly, periods)
    _sheet(book, "Parameters", pd.DataFrame([(k, str(v)) for k, v in flatten(r.strategy)], columns=["parameter", "value"]), {}, widths={"parameter": 34, "value": 40})
    for name, frame in r.extra.items():
        if frame is not None:
            _sheet(book, name[:31], frame, {c: INR for c in frame.columns if c in ("pnl", "net_pnl", "gross_pnl")})
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def build_report(title: str, kind: str, info: List[Tuple[str, Any]], strategy: Dict[str, Any], daily: pd.DataFrame,
                 trades: pd.DataFrame, legs: pd.DataFrame, risk_free_pct: float = 6.0,
                 metrics: Optional[Dict[str, Any]] = None, extra_sheets: Optional[Dict[str, pd.DataFrame]] = None) -> bytes:
    """The Excel workbook."""
    return write_excel(prepare(title, kind, info, strategy, daily, trades, legs, risk_free_pct, metrics, extra_sheets))


def build_html_report(title: str, kind: str, info: List[Tuple[str, Any]], strategy: Dict[str, Any], daily: pd.DataFrame,
                      trades: pd.DataFrame, legs: pd.DataFrame, risk_free_pct: float = 6.0,
                      metrics: Optional[Dict[str, Any]] = None, extra_sheets: Optional[Dict[str, pd.DataFrame]] = None) -> bytes:
    """The single-file HTML page."""
    return build_html(prepare(title, kind, info, strategy, daily, trades, legs, risk_free_pct, metrics, extra_sheets)).encode("utf-8")

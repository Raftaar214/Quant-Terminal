"""Excel reports for backtests and forward tests: summary, charts, tradebook, legs and settings."""
from __future__ import annotations

import io
import json
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import pandas as pd
from openpyxl import Workbook
from openpyxl.chart import AreaChart, BarChart, LineChart, Reference
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .metrics import compute_metrics, period_table

HEADER_FILL = PatternFill("solid", fgColor="12303B")
HEADER_FONT = Font(bold=True, color="FFFFFF")
MONEY = "#,##0.00;[Red]-#,##0.00"
METRICS: List[Tuple[str, str, str]] = [
    ("total_pnl", "Net P&L (Rs)", MONEY), ("gross_pnl", "Gross P&L (Rs)", MONEY), ("costs", "Costs (Rs)", MONEY),
    ("costs_pct_of_gross", "Costs as % of gross", "0.00"), ("capital", "Average capital (Rs)", MONEY),
    ("peak_margin", "Peak margin used (Rs)", MONEY), ("peak_utilisation_pct", "Peak margin utilisation %", "0.00"),
    ("avg_utilisation_pct", "Average margin utilisation %", "0.00"), ("return_pct", "Return %", "0.00"),
    ("cagr_pct", "CAGR %", "0.00"), ("max_dd", "Maximum drawdown (Rs)", MONEY), ("max_dd_pct", "Maximum drawdown %", "0.00"),
    ("sharpe", "Sharpe ratio", "0.00"), ("sortino", "Sortino ratio", "0.00"), ("calmar", "Calmar ratio", "0.00"),
    ("entries", "Trades", "0"), ("entry_win_rate", "Trade win rate %", "0.00"), ("avg_win", "Average winning trade (Rs)", MONEY),
    ("avg_loss", "Average losing trade (Rs)", MONEY), ("profit_factor", "Profit factor", "0.00"), ("expectancy", "Average P&L per trade (Rs)", MONEY),
    ("days", "Trading days", "0"), ("active_days", "Days with P&L", "0"), ("day_win_rate", "Winning days %", "0.00"),
    ("best_day", "Best day (Rs)", MONEY), ("worst_day", "Worst day (Rs)", MONEY), ("limit_days", "Days the daily loss limit was hit", "0"),
]


def _flatten(value: Any, prefix: str = "") -> Iterable[Tuple[str, Any]]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _flatten(item, f"{prefix}.{key}" if prefix else str(key))
    elif isinstance(value, list) and value and all(isinstance(x, dict) for x in value):
        for number, item in enumerate(value, 1):
            yield from _flatten(item, f"{prefix}[{number}]")
    else:
        yield prefix, json.dumps(value) if isinstance(value, list) else value


def _table(sheet, frame: pd.DataFrame, money: Sequence[str] = (), start_row: int = 1) -> None:
    columns = list(frame.columns)
    for col, name in enumerate(columns, 1):
        cell = sheet.cell(row=start_row, column=col, value=name.replace("_", " ").capitalize())
        cell.font, cell.fill = HEADER_FONT, HEADER_FILL
    for row, values in enumerate(frame.itertuples(index=False), start_row + 1):
        for col, value in enumerate(values, 1):
            if isinstance(value, float) and pd.isna(value):
                value = None
            elif hasattr(value, "item"):
                value = value.item()
            cell = sheet.cell(row=row, column=col, value=value)
            if columns[col - 1] in money:
                cell.number_format = MONEY
    for col, name in enumerate(columns, 1):
        width = max([len(str(name))] + [len(str(v)) for v in frame.iloc[:200, col - 1].tolist()]) if len(frame) else len(name)
        sheet.column_dimensions[get_column_letter(col)].width = min(max(width + 2, 10), 60)
    sheet.freeze_panes = sheet.cell(row=start_row + 1, column=1)


def _daily_curves(daily: pd.DataFrame) -> pd.DataFrame:
    frame = daily.copy()
    if frame.empty:
        return pd.DataFrame(columns=["date", "pnl", "cumulative_pnl", "drawdown"])
    frame["cumulative_pnl"] = frame["pnl"].cumsum()
    peak = frame["cumulative_pnl"].clip(lower=0).cummax().combine(frame["cumulative_pnl"].cummax(), max)
    frame["drawdown"] = frame["cumulative_pnl"] - peak
    ordered = ["date", "pnl", "cumulative_pnl", "drawdown"] + [c for c in frame.columns if c not in ("date", "pnl", "cumulative_pnl", "drawdown")]
    return frame[ordered]


def _chart(kind, title: str, y_title: str, sheet, column: int, rows: int, color: str):
    chart = kind()
    chart.title, chart.y_axis.title, chart.height, chart.width, chart.legend = title, y_title, 8, 26, None
    chart.y_axis.numFmt = "#,##0"
    data = Reference(sheet, min_col=column, min_row=1, max_row=rows + 1)
    chart.add_data(data, titles_from_data=True)
    chart.set_categories(Reference(sheet, min_col=1, min_row=2, max_row=rows + 1))
    series = chart.series[0]
    series.graphicalProperties.line.solidFill = color
    if kind is not LineChart:
        series.graphicalProperties.solidFill = color
    chart.x_axis.delete = False
    chart.y_axis.delete = False
    return chart


def build_report(title: str, kind: str, info: List[Tuple[str, Any]], strategy: Dict[str, Any], daily: pd.DataFrame,
                 trades: pd.DataFrame, legs: pd.DataFrame, risk_free_pct: float = 6.0,
                 metrics: Optional[Dict[str, Any]] = None, extra_sheets: Optional[Dict[str, pd.DataFrame]] = None) -> bytes:
    """Return an .xlsx file. Charts are native Excel charts built from the Daily and Monthly sheets."""
    metrics = metrics or compute_metrics(daily, trades, risk_free_pct)
    curves = _daily_curves(daily)
    periods = period_table(daily)
    book = Workbook()

    summary = book.active
    summary.title = "Summary"
    summary["A1"] = title
    summary["A1"].font = Font(bold=True, size=16)
    summary["A2"] = kind
    summary["A2"].font = Font(italic=True, color="52646A")
    row = 4
    for label, value in info:
        summary.cell(row=row, column=1, value=label).font = Font(bold=True)
        summary.cell(row=row, column=2, value=value)
        row += 1
    row += 1
    summary.cell(row=row, column=1, value="Performance").font = Font(bold=True, size=13)
    row += 1
    for key, label, fmt in METRICS:
        if key not in metrics:
            continue
        summary.cell(row=row, column=1, value=label)
        cell = summary.cell(row=row, column=2, value=metrics.get(key))
        cell.number_format, cell.alignment = fmt, Alignment(horizontal="right")
        row += 1
    summary.column_dimensions["A"].width, summary.column_dimensions["B"].width = 36, 28

    daily_sheet = book.create_sheet("Daily P&L")
    _table(daily_sheet, curves, money=("pnl", "cumulative_pnl", "drawdown", "capital", "intraday_max_dd", "margin_peak"))
    monthly = pd.DataFrame(periods["monthly"]).rename(columns={"period": "month"}) if periods["monthly"] else pd.DataFrame(columns=["month", "pnl"])
    monthly_sheet = book.create_sheet("Monthly")
    _table(monthly_sheet, monthly, money=("pnl",))
    for name, key, label in (("Yearly", "yearly", "year"), ("Weekday", "weekday", "weekday")):
        frame = pd.DataFrame(periods[key]).rename(columns={"period": label}) if periods[key] else pd.DataFrame(columns=[label, "pnl"])
        _table(book.create_sheet(name), frame, money=("pnl",))

    charts = book.create_sheet("Charts", 1)
    if len(curves):
        charts.add_chart(_chart(LineChart, "Cumulative net P&L", "Rs", daily_sheet, 3, len(curves), "0A6C74"), "A1")
        charts.add_chart(_chart(AreaChart, "Drawdown", "Rs", daily_sheet, 4, len(curves), "B4342D"), "A18")
    if len(monthly):
        charts.add_chart(_chart(BarChart, "Net P&L by month", "Rs", monthly_sheet, 2, len(monthly), "0A6C74"), "A35")
    if not len(curves):
        charts["A1"] = "No daily P&L yet, so there is nothing to chart."

    _table(book.create_sheet("Tradebook"), trades, money=("net_credit", "gross_pnl", "costs", "net_pnl"))
    _table(book.create_sheet("Legs"), legs, money=("gross_pnl", "costs", "pnl", "entry_price", "exit_price", "ltp"))
    for name, frame in (extra_sheets or {}).items():
        _table(book.create_sheet(name), frame, money=("pnl", "entry_price", "ltp"))

    settings = book.create_sheet("Strategy settings")
    rows = pd.DataFrame(list(_flatten(strategy)), columns=["setting", "value"])
    _table(settings, rows)

    output = io.BytesIO()
    book.save(output)
    return output.getvalue()

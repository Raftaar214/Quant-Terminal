"""Everything a backtest or forward test report shows, worked out once from daily P&L, trades and legs.

The HTML page (report_html) and the Excel workbook (report) both read this, so the two always agree.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

from .metrics import compute_metrics

TRADE_COLUMNS = ["entry_id", "symbol", "date", "expiry", "structure", "signal_ts", "fill_ts", "exit_ts", "legs", "net_credit", "exit_reason",
                 "gross_pnl", "costs", "net_pnl", "flags"]
LEG_COLUMNS = ["entry_id", "symbol", "expiry", "type", "strike", "action", "qty", "entry_ts", "entry_price", "exit_ts", "exit_price", "reason", "gross_pnl", "costs"]

# (key, label, kind) in the order the reports list them; kind: inr, pct, ratio, int, days
METRIC_ROWS: List[Tuple[str, str, str]] = [
    ("total_pnl", "Net P&L", "inr"), ("return_pct", "Return", "pct"), ("cagr_pct", "CAGR", "pct"), ("max_dd", "Max drawdown", "inr"),
    ("max_dd_pct", "Max drawdown %", "pct"), ("sharpe", "Sharpe", "ratio"), ("sortino", "Sortino", "ratio"), ("calmar", "Calmar", "ratio"),
    ("entries", "Entries", "int"), ("entry_win_rate", "Entry win rate", "pct"), ("day_win_rate", "Day win rate", "pct"),
    ("profit_factor", "Profit factor", "ratio"), ("expectancy", "Expectancy / entry", "inr"), ("avg_win", "Average win", "inr"),
    ("avg_loss", "Average loss", "inr"), ("stop_hit_pct", "Stop-hit rate", "pct"), ("target_hit_pct", "Target-hit rate", "pct"),
    ("limit_days", "Daily-limit days", "int"), ("best_day", "Best day", "inr"), ("worst_day", "Worst day", "inr"), ("worst_day_pct", "Worst day %", "pct"),
    ("worst_week", "Worst week", "inr"), ("worst_week_pct", "Worst week %", "pct"), ("worst_intraday", "Worst intraday", "inr"),
    ("worst_intraday_pct", "Worst intraday %", "pct"), ("longest_dd_days", "Longest drawdown (days)", "int"), ("active_days", "Active days", "int"),
    ("gross_pnl", "Gross P&L", "inr"), ("costs", "Costs", "inr"), ("costs_pct_of_gross", "Costs % of gross", "pct"),
    ("capital", "Average capital", "inr"), ("peak_margin", "Peak margin used", "inr"), ("peak_utilisation_pct", "Peak margin utilisation", "pct"),
]
CARD_KEYS = ["total_pnl", "return_pct", "cagr_pct", "max_dd_pct", "sharpe", "calmar", "entries", "entry_win_rate", "day_win_rate", "profit_factor",
             "worst_day", "worst_day_pct", "worst_intraday_pct", "costs"]


@dataclass
class ReportData:
    title: str                      # e.g. "0dte v2 · run #211"
    kind: str                       # "Backtest report" or "Forward test report"
    period: str                     # "2024-01-04 → 2026-11-03"
    info: List[Tuple[str, str]]     # the Run table
    strategy: Dict[str, Any]
    metrics: Dict[str, Any]
    days: pd.DataFrame              # one row per day with entries or P&L
    trades: pd.DataFrame
    legs: pd.DataFrame
    monthly: pd.DataFrame
    weekly: pd.DataFrame
    yearly: pd.DataFrame
    extra: Dict[str, pd.DataFrame] = field(default_factory=dict)   # more tables (skipped entries, open positions)
    generated: str = ""


def flatten(value: Any, prefix: str = "") -> Iterable[Tuple[str, Any]]:
    """Strategy settings as parameter paths: legs.list.0.strike.delta = 15.0. Empty settings are left out."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from flatten(item, f"{prefix}.{key}" if prefix else str(key))
    elif isinstance(value, list) and value and all(isinstance(x, (dict, list)) for x in value):
        for number, item in enumerate(value):
            yield from flatten(item, f"{prefix}.{number}")
    elif value is None or value == [] or value == {}:
        return
    elif isinstance(value, list):
        yield prefix, ", ".join(str(x) for x in value)
    else:
        yield prefix, value


def leg_text(leg: Dict[str, Any]) -> str:
    """SELL CE 21700 ×50 @ 7.57 → 0.00 (expiry)"""
    strike = leg.get("strike")
    strike_text = "" if strike is None or (isinstance(strike, float) and math.isnan(strike)) else f" {float(strike):g}"
    out = f"{leg.get('action', '')} {leg.get('type', '')}{strike_text} ×{float(leg.get('qty') or 0):g} @ {float(leg.get('entry_price') or 0):.2f}"
    exit_price = leg.get("exit_price")
    if exit_price is None or (isinstance(exit_price, float) and math.isnan(exit_price)):
        last = leg.get("ltp")
        return out + (f" → {float(last):.2f} (open)" if last is not None and not (isinstance(last, float) and math.isnan(last)) else " (open)")
    return out + f" → {float(exit_price):.2f} ({leg.get('reason') or ''})"


def legs_by_entry(legs: pd.DataFrame) -> pd.Series:
    """Each entry's legs as one line of text, built column-wise (fast for thousands of legs)."""
    def col(name):
        return legs[name] if name in legs else pd.Series([None] * len(legs), index=legs.index)

    strike = pd.to_numeric(col("strike"), errors="coerce")
    strike_text = strike.map(lambda s: "" if pd.isna(s) else f" {s:g}")
    qty = pd.to_numeric(col("qty"), errors="coerce").fillna(0).map(lambda q: f"{q:g}")
    entry = pd.to_numeric(col("entry_price"), errors="coerce").fillna(0).map(lambda p: f"{p:.2f}")
    exit_price = pd.to_numeric(col("exit_price"), errors="coerce")
    last = pd.to_numeric(col("ltp"), errors="coerce")
    tail = pd.Series(
        [f" → {x:.2f} ({r or ''})" if not pd.isna(x) else (f" → {l:.2f} (open)" if not pd.isna(l) else " (open)")
         for x, r, l in zip(exit_price, col("reason"), last)], index=legs.index)
    text = col("action").astype(str) + " " + col("type").astype(str) + strike_text + " ×" + qty + " @ " + entry + tail
    return text.groupby(legs["entry_id"]).agg("; ".join)


def _as_str_date(series: pd.Series) -> pd.Series:
    return series.astype(str).str[:10]


def _period_table(days: pd.DataFrame, key: pd.Series, label: str) -> pd.DataFrame:
    if days.empty:
        return pd.DataFrame(columns=[label, "pnl", "days", "win_rate", "entries", "roi_pct"])
    groups = days.groupby(key)
    capital = groups["capital"].apply(lambda s: s[s > 0].mean() if (s > 0).any() else np.nan)
    pnl = groups["pnl"].sum()
    out = pd.DataFrame({label: pnl.index.astype(str), "pnl": pnl.values, "days": groups.size().values,
                        "win_rate": (100.0 * groups["pnl"].apply(lambda s: (s > 0).mean())).values,
                        "entries": groups["entries"].sum().astype(int).values,
                        "roi_pct": (100.0 * pnl / capital).values})
    return out


def _longest_drawdown_days(dates: List[str], cumulative: np.ndarray) -> int:
    """Calendar days from a peak until the equity next reaches it (or the last day)."""
    longest, peak, peak_at = 0, 0.0, None
    for day, value in zip(dates, cumulative):
        stamp = pd.Timestamp(day)
        if value >= peak - 1e-9:
            if peak_at is not None:
                longest = max(longest, (stamp - peak_at).days)
            peak, peak_at = max(peak, value), stamp
        elif peak_at is None:
            peak_at = stamp
    if len(dates) and peak_at is not None and cumulative[-1] < peak - 1e-9:
        longest = max(longest, (pd.Timestamp(dates[-1]) - peak_at).days)
    return int(longest)


def _days_to_expiry(day: str, expiry: Optional[str], calendar: Dict[str, int]) -> Optional[int]:
    if not expiry or expiry in ("nan", "None"):
        return None
    if day in calendar and expiry in calendar:
        return calendar[expiry] - calendar[day]
    return int(np.busday_count(day, expiry)) if expiry >= day else 0


def prepare(title: str, kind: str, info: List[Tuple[str, Any]], strategy: Dict[str, Any], daily: pd.DataFrame, trades: pd.DataFrame,
            legs: pd.DataFrame, risk_free_pct: float = 6.0, metrics: Optional[Dict[str, Any]] = None,
            extra: Optional[Dict[str, pd.DataFrame]] = None) -> ReportData:
    daily = daily.copy() if daily is not None else pd.DataFrame()
    for column, default in (("date", ""), ("pnl", 0.0), ("capital", 0.0), ("limit_hit", False), ("intraday_max_dd", np.nan)):
        if column not in daily:
            daily[column] = default
    trades = trades.copy() if trades is not None and len(trades) else pd.DataFrame(columns=TRADE_COLUMNS)
    for column in TRADE_COLUMNS:
        if column not in trades:
            trades[column] = None
    legs = legs.copy() if legs is not None and len(legs) else pd.DataFrame(columns=LEG_COLUMNS)
    daily["date"] = _as_str_date(daily["date"])
    trades["date"] = _as_str_date(trades["date"])
    daily = daily.sort_values("date").reset_index(drop=True)
    if "entries" not in daily:
        counts = trades.groupby("date").size()
        daily["entries"] = daily["date"].map(counts).fillna(0).astype(int)
    daily["intraday_max_dd"] = daily["intraday_max_dd"].fillna(daily["pnl"].clip(upper=0.0))
    metrics = dict(metrics or compute_metrics(daily, trades, risk_free_pct))

    # the full trading calendar gives days to expiry; the tables keep only days that traded or carried P&L
    calendar = {d: i for i, d in enumerate(daily["date"])}
    expiry_of = trades.dropna(subset=["expiry"]).groupby("date")["expiry"].first().astype(str).str[:10]
    daily["cumulative"] = daily["pnl"].cumsum()
    days = daily[(daily["entries"] > 0) | (daily["pnl"].abs() > 1e-9)].copy().reset_index(drop=True)
    days["expiry"] = days["date"].map(expiry_of)
    days["dte"] = [_days_to_expiry(d, e if isinstance(e, str) else None, calendar) for d, e in zip(days["date"], days["expiry"])]
    capital = days["capital"].where(days["capital"] > 0)
    days["equity"] = days["capital"].fillna(0.0) + days["cumulative"]
    peak = np.maximum.accumulate(np.r_[0.0, days["cumulative"].to_numpy()])[1:] if len(days) else np.zeros(0)
    days["drawdown"] = days["cumulative"] - peak
    days["drawdown_pct"] = 100.0 * days["drawdown"] / capital
    days["roi_pct"] = 100.0 * days["pnl"] / capital
    days["worst_pct"] = 100.0 * days["intraday_max_dd"] / capital

    stamps = pd.to_datetime(days["date"]) if len(days) else pd.Series(dtype="datetime64[ns]")
    monthly = _period_table(days, stamps.dt.strftime("%Y-%m") if len(days) else stamps, "month")
    weekly = _period_table(days, (stamps - pd.to_timedelta(stamps.dt.weekday, unit="D")).dt.strftime("%Y-%m-%d") if len(days) else stamps, "week")
    yearly = _period_table(days, stamps.dt.year if len(days) else stamps, "year")

    reasons = trades["exit_reason"].fillna("").astype(str)
    count = len(trades)
    metrics.update(
        stop_hit_pct=100.0 * reasons.str.contains("stop").mean() if count else None,
        target_hit_pct=100.0 * reasons.str.contains("target").mean() if count else None,
        worst_day_pct=float(days["roi_pct"].min()) if days["roi_pct"].notna().any() else None,
        worst_week=float(weekly["pnl"].min()) if len(weekly) else None,
        worst_week_pct=float(weekly["roi_pct"].min()) if weekly["roi_pct"].notna().any() else None,
        worst_intraday=float(days["intraday_max_dd"].min()) if len(days) else None,
        worst_intraday_pct=float(days["worst_pct"].min()) if days["worst_pct"].notna().any() else None,
        longest_dd_days=_longest_drawdown_days(days["date"].tolist(), days["cumulative"].to_numpy()) if len(days) else 0,
        active_days=int(len(days)))

    # a readable legs column for each trade, from the leg records
    if len(legs) and "entry_id" in legs:
        trades["legs"] = trades["entry_id"].map(legs_by_entry(legs)).fillna(trades["legs"])
    if "date" not in legs and len(legs):
        legs["date"] = legs["entry_id"].map(trades.set_index("entry_id")["date"]) if len(trades) else None
    period = f"{days['date'].iloc[0]} → {days['date'].iloc[-1]}" if len(days) else (f"{daily['date'].iloc[0]} → {daily['date'].iloc[-1]}" if len(daily) else "–")
    from datetime import datetime
    return ReportData(title=title, kind=kind, period=period, info=[(k, "" if v is None else str(v)) for k, v in info], strategy=strategy or {},
                      metrics=metrics, days=days, trades=trades, legs=legs, monthly=monthly, weekly=weekly, yearly=yearly, extra=dict(extra or {}),
                      generated=datetime.now().strftime("%Y-%m-%d %H:%M"))


def strategy_json(strategy: Dict[str, Any]) -> str:
    return json.dumps(strategy, indent=2, ensure_ascii=False, default=str)

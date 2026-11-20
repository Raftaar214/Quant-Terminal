"""Performance statistics from daily P&L and trade records."""
from __future__ import annotations

import math
from typing import Any, Dict

import numpy as np
import pandas as pd

TRADING_DAYS = 252


def _clean(value: Any) -> Any:
    if value is None:
        return None
    number = float(value)
    return round(number, 4) if math.isfinite(number) else None


def compute_metrics(daily: pd.DataFrame, trades: pd.DataFrame, risk_free_pct: float = 6.0) -> Dict[str, Any]:
    days = len(daily)
    pnl = daily["pnl"].to_numpy(dtype=float) if days else np.zeros(0)
    capital_series = daily["capital"].to_numpy(dtype=float) if days else np.zeros(0)
    deployed = capital_series[capital_series > 0]
    capital = float(deployed.mean()) if deployed.size else 0.0
    total = float(pnl.sum())
    cumulative = np.cumsum(pnl)
    peak = np.maximum.accumulate(np.r_[0.0, cumulative])[1:] if days else np.zeros(0)
    drawdown = cumulative - peak
    max_dd = float(drawdown.min()) if days else 0.0

    out: Dict[str, Any] = {
        "capital": _clean(capital), "days": days, "total_pnl": _clean(total), "max_dd": _clean(max_dd),
        "return_pct": None, "cagr_pct": None, "max_dd_pct": None, "sharpe": None, "sortino": None, "calmar": None,
    }
    if capital > 0 and days:
        returns = pnl / capital
        out["return_pct"] = _clean(100.0 * total / capital)
        out["max_dd_pct"] = _clean(100.0 * max_dd / capital)
        first, last = pd.Timestamp(daily["date"].iloc[0]), pd.Timestamp(daily["date"].iloc[-1])
        years = max((last - first).days + 1, 1) / 365.25
        growth = 1.0 + total / capital
        if growth > 0:
            out["cagr_pct"] = _clean(100.0 * (growth ** (1.0 / years) - 1.0))
        excess = returns - risk_free_pct / 100.0 / TRADING_DAYS
        spread = returns.std(ddof=1) if days > 1 else 0.0
        if spread > 0:
            out["sharpe"] = _clean(excess.mean() / spread * math.sqrt(TRADING_DAYS))
        downside = np.sqrt(np.mean(np.minimum(excess, 0.0) ** 2))
        if downside > 0:
            out["sortino"] = _clean(excess.mean() / downside * math.sqrt(TRADING_DAYS))
        if max_dd < 0 and out["cagr_pct"] is not None:
            out["calmar"] = _clean(out["cagr_pct"] / abs(out["max_dd_pct"]))

    active = pnl[pnl != 0]
    out.update(active_days=int(active.size), day_win_rate=_clean(100.0 * (active > 0).mean()) if active.size else None,
               best_day=_clean(pnl.max()) if days else None, worst_day=_clean(pnl.min()) if days else None,
               limit_days=int(daily["limit_hit"].sum()) if days else 0)

    out.update(peak_margin=None, peak_utilisation_pct=None, avg_utilisation_pct=None)
    if days and "margin_peak" in daily and daily["margin_peak"].notna().all():
        peaks = daily["margin_peak"].to_numpy(dtype=float)
        used = (peaks > 0) & (capital_series > 0)
        out["peak_margin"] = _clean(peaks.max())
        if used.any():
            ratio = 100.0 * peaks[used] / capital_series[used]
            out["peak_utilisation_pct"], out["avg_utilisation_pct"] = _clean(ratio.max()), _clean(ratio.mean())

    count = len(trades)
    out["entries"] = count
    if count:
        net = trades["net_pnl"].to_numpy(dtype=float)
        wins, losses = net[net > 0], net[net <= 0]
        loss_sum = float(losses.sum())
        out.update(entry_win_rate=_clean(100.0 * wins.size / count), avg_win=_clean(wins.mean()) if wins.size else 0.0,
                   avg_loss=_clean(losses.mean()) if losses.size else 0.0,
                   profit_factor=_clean(float(wins.sum()) / abs(loss_sum)) if loss_sum < 0 else None,
                   expectancy=_clean(net.mean()), gross_pnl=_clean(trades["gross_pnl"].sum()), costs=_clean(trades["costs"].sum()))
        gross = float(trades["gross_pnl"].sum())
        out["costs_pct_of_gross"] = _clean(100.0 * float(trades["costs"].sum()) / abs(gross)) if gross else None
    else:
        out.update(entry_win_rate=None, avg_win=None, avg_loss=None, profit_factor=None, expectancy=None,
                   gross_pnl=0.0, costs=0.0, costs_pct_of_gross=None)
    return out


def period_table(daily: pd.DataFrame) -> Dict[str, list]:
    """P&L by month, weekday and year for the results page."""
    if daily.empty:
        return {"monthly": [], "weekday": [], "yearly": []}
    frame = daily.assign(stamp=pd.to_datetime(daily["date"]))
    monthly = frame.groupby(frame["stamp"].dt.strftime("%Y-%m"))["pnl"].sum()
    yearly = frame.groupby(frame["stamp"].dt.year)["pnl"].sum()
    names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    weekday = frame.groupby(frame["stamp"].dt.weekday)["pnl"].sum()
    return {"monthly": [{"period": k, "pnl": round(float(v), 2)} for k, v in monthly.items()],
            "yearly": [{"period": str(k), "pnl": round(float(v), 2)} for k, v in yearly.items()],
            "weekday": [{"period": names[int(k)], "pnl": round(float(v), 2)} for k, v in weekday.items()]}

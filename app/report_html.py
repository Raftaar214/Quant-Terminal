"""A single-file HTML report for a backtest or forward test: cards, charts with hover values, monthly heatmap, every metric,
the strategy's parameters, day-wise P&L and every trade. Opens offline in any browser; light and dark themes."""
from __future__ import annotations

import html
import json
import math
from typing import Any, Callable, List, Optional, Sequence

import numpy as np
import pandas as pd

from .report_data import CARD_KEYS, METRIC_ROWS, ReportData, flatten, strategy_json

W, H, LEFT, RIGHT, TOP, BOTTOM = 960, 260, 72, 944, 12, 232
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
e = html.escape


def _ok(v: Any) -> bool:
    return v is not None and not (isinstance(v, float) and (math.isnan(v) or math.isinf(v)))


def inr(v: Any, decimals: int = 0) -> str:
    """₹11,78,299 with Indian grouping and a true minus sign."""
    if not _ok(v):
        return "–"
    v = float(v)
    sign = "−" if v < 0 else ""
    whole, _, frac = f"{abs(v):.{decimals}f}".partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    return f"{sign}₹{whole}" + (f".{frac}" if frac else "")


def compact(v: float) -> str:
    """₹46K, −₹4.9K, ₹1.2L, ₹1.05Cr"""
    if not _ok(v):
        return "–"
    sign, a = ("−" if v < 0 else ""), abs(float(v))
    for size, unit, places in ((1e7, "Cr", 2), (1e5, "L", 1), (1e3, "K", 1)):
        if a >= size:
            text = f"{a / size:.{places}f}".rstrip("0").rstrip(".")
            return f"{sign}₹{text}{unit}"
    return f"{sign}₹{a:.0f}"


def pct(v: Any) -> str:
    return f"{float(v):.2f}%".replace("-", "−") if _ok(v) else "–"


def number(v: Any, kind: str) -> str:
    if not _ok(v):
        return "–"
    if kind == "inr":
        return inr(v)
    if kind == "pct":
        return pct(v)
    if kind == "int":
        return f"{int(round(float(v))):,}"
    return f"{float(v):.2f}".replace("-", "−")


def tone(v: Any) -> str:
    return "pos" if _ok(v) and float(v) > 0 else ("neg" if _ok(v) and float(v) < 0 else "")


# ---------------------------------------------------------------------------------------------------------- charts
def _nice_step(span: float, target: int = 4) -> float:
    if span <= 0:
        return 1.0
    raw = span / target
    power = 10 ** math.floor(math.log10(raw))
    return next(m * power for m in (1, 2, 2.5, 5, 10) if m * power >= raw)


def _axis(lo: float, hi: float, fmt: Callable[[float], str], zero: bool = True):
    if zero:
        lo, hi = min(lo, 0.0), max(hi, 0.0)
    if hi - lo < 1e-9:
        hi = lo + 1.0
    step = _nice_step(hi - lo)
    lo, hi = math.floor(lo / step) * step, math.ceil(hi / step) * step
    y = lambda v: BOTTOM - (BOTTOM - TOP) * (v - lo) / (hi - lo)
    ticks = "".join(f'<line class="grid" x1="{LEFT}" x2="{RIGHT}" y1="{y(t):.1f}" y2="{y(t):.1f}"/><text class="tick" x="{LEFT - 8}" y="{y(t) + 4:.1f}" text-anchor="end">{e(fmt(t))}</text>'
                    for t in np.arange(lo, hi + step / 2, step))
    return y, ticks


def _year_marks(labels: Sequence[str], xs: Sequence[float]) -> str:
    out, last = "", None
    for label, x in zip(labels, xs):
        if label[:4] != last:
            out += f'<text class="tick" x="{x:.1f}" y="{H - 8}">{e(label[:4])}</text>'
            last = label[:4]
    return out


def _chart(svg: str, xs: Sequence[float], tips: Sequence[str], kind: str) -> str:
    data = json.dumps({"kind": kind, "xs": [round(x, 1) for x in xs], "tips": list(tips)}, ensure_ascii=True).replace("</", "<\\/")
    return f'<div class="chart">{svg}<div class="tip" hidden></div><script type="application/json">{data}</script></div>'


def line_chart(labels: Sequence[str], values: Sequence[float], label: str, fmt: Callable[[float], str], tip_fmt: Callable[[float], str],
               area: bool = False, color: str = "var(--series-1)", zero: bool = True) -> str:
    if not len(values):
        return '<p class="muted">No data yet.</p>'
    values = [float(v) if _ok(v) else 0.0 for v in values]
    n = len(values)
    xs = [LEFT + (RIGHT - LEFT) * (i / max(1, n - 1)) for i in range(n)]
    y, ticks = _axis(min(values), max(values), fmt, zero)
    base = y(0) if zero else BOTTOM
    points = " ".join(f"{x:.1f},{y(v):.1f}" for x, v in zip(xs, values))
    shape = (f'<polygon class="area" points="{xs[0]:.1f},{y(0):.1f} {points} {xs[-1]:.1f},{y(0):.1f}"/>' if area else "")
    svg = (f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{e(label)}">{ticks}<line class="axis" x1="{LEFT}" x2="{RIGHT}" y1="{base:.1f}" y2="{base:.1f}"/>'
           f'{shape}<polyline class="line" style="stroke:{"var(--neg-line)" if area else color}" points="{points}"/>{_year_marks(labels, xs)}'
           f'<line class="cross" x1="0" x2="0" y1="{TOP}" y2="{BOTTOM}" visibility="hidden"/></svg>')
    return _chart(svg, xs, [f"{e(l)}<br><b>{e(tip_fmt(v))}</b>" for l, v in zip(labels, values)], "line")


def bar_chart(labels: Sequence[str], values: Sequence[Optional[float]], label: str, tips: Sequence[str]) -> str:
    vals = [float(v) if _ok(v) else 0.0 for v in values]
    if not vals:
        return '<p class="muted">No data yet.</p>'
    n = len(vals)
    slot = (RIGHT - LEFT) / n
    xs = [LEFT + slot * (i + 0.5) for i in range(n)]
    y, ticks = _axis(min(vals), max(vals), lambda t: f"{t:g}%")
    width = max(1.0, slot * 0.78)
    bars = "".join(f'<rect class="bar {"pos" if v >= 0 else "neg"}" x="{x - width / 2:.1f}" y="{min(y(v), y(0)):.1f}" width="{width:.1f}" '
                   f'height="{max(0.6, abs(y(v) - y(0))):.1f}"/>' for x, v in zip(xs, vals))
    marks = _year_marks(labels, xs) if n > 14 and len(str(labels[0])) > 4 else "".join(
        f'<text class="tick" x="{x:.1f}" y="{H - 8}" text-anchor="middle">{e(str(l))}</text>' for x, l in zip(xs, labels)) if n <= 14 else ""
    svg = (f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{e(label)}">{ticks}{bars}<line class="axis" x1="{LEFT}" x2="{RIGHT}" y1="{y(0):.1f}" y2="{y(0):.1f}"/>'
           f'{marks}<line class="cross" x1="0" x2="0" y1="{TOP}" y2="{BOTTOM}" visibility="hidden"/></svg>')
    return _chart(svg, xs, tips, "bar")


def _roi_bars(frame: pd.DataFrame, key: str, title: str, note: str) -> str:
    if frame.empty:
        return ""
    labels = frame[key].astype(str).tolist()
    tips = [f"{e(l)}<br><b>{e(pct(r))}</b> · {e(inr(p))}" for l, r, p in zip(labels, frame["roi_pct"], frame["pnl"])]
    return f"<section class='card'><h2>{e(title)}</h2><p class='muted'>{e(note)}</p>{bar_chart(labels, frame['roi_pct'].tolist(), title, tips)}</section>"


# ---------------------------------------------------------------------------------------------------------- tables
def _heatmap(r: ReportData) -> str:
    if r.monthly.empty:
        return ""
    data = {m: (p, roi) for m, p, roi in zip(r.monthly["month"], r.monthly["pnl"], r.monthly["roi_pct"])}
    biggest = max(abs(p) for p, _ in data.values()) or 1.0
    years = sorted({m[:4] for m in data})
    body = ""
    for year in years:
        cells, total = "", 0.0
        for i, name in enumerate(MONTHS, 1):
            key = f"{year}-{i:02d}"
            if key not in data:
                cells += '<td class="hm empty">–</td>'
                continue
            p, roi = data[key]
            total += p
            t = 15 + 45 * abs(p) / biggest
            cells += (f'<td class="hm {"pos" if p >= 0 else "neg"}" style="--t:{t:.0f}%" title="{key}: {e(inr(p))} · ROI {e(pct(roi))}">'
                      f'{e(compact(p))}<small>{e(pct(roi))}</small></td>')
        body += f'<tr><th>{year}</th>{cells}<td class="num {tone(total)}"><b>{e(inr(total))}</b></td></tr>'
    head = "".join(f"<th>{m}</th>" for m in MONTHS)
    return (f'<section class="card"><h2>Monthly P&amp;L (with ROI on capital)</h2><div class="scroll-x"><table class="heat"><thead><tr><th></th>{head}<th>Year</th>'
            f'</tr></thead><tbody>{body}</tbody></table></div></section>')


def _kv(rows: Sequence[tuple], numeric: bool = False) -> str:
    cls = " class='num'" if numeric else ""
    return "<table class='kv'>" + "".join(f"<tr><th>{e(str(k))}</th><td{cls}>{e(str(v))}</td></tr>" for k, v in rows) + "</table>"


def _data_table(caption: str, columns: Sequence[tuple], rows: List[list]) -> str:
    """columns: (title, kind) with kind '' text, 'inr', 'pct', 'int', 'num2'."""
    head = "".join(f'<th class="{"num" if kind else ""}">{e(title)}</th>' for title, kind in columns)
    body = []
    for row in rows:
        cells = []
        for (title, kind), v in zip(columns, row):
            if not kind:
                cells.append(f"<td>{e('' if v is None or (isinstance(v, float) and math.isnan(v)) else str(v))}</td>")
            elif kind == "num2":
                cells.append(f'<td class="num">{"–" if not _ok(v) else f"{float(v):,.2f}"}</td>')
            else:
                signed = kind in ("inr", "pct") and title not in ("Capital", "Equity") and not title.startswith("Net credit")
                cells.append(f'<td class="num {tone(v) if signed else ""}">{e(number(v, kind))}</td>')
        body.append("<tr>" + "".join(cells) + "</tr>")
    return (f'<section class="card"><div class="table-wrap"><table class="data"><caption>{e(caption)}</caption><thead><tr>{head}</tr></thead>'
            f'<tbody>{"".join(body)}</tbody></table></div></section>')


def _ts(value: Any) -> str:
    text = "" if value is None or (isinstance(value, float) and math.isnan(value)) else str(value)
    return text.replace("T", " ")[:16]


CSS = """
:root { --page:#f9f9f7; --surface:#fcfcfb; --surface-2:#f1f0ec; --ink:#0b0b0b; --ink-2:#52514e; --muted:#898781;
  --grid:#e1e0d9; --axis:#c3c2b7; --border:rgba(11,11,11,.10); --series-1:#2a78d6; --series-2:#8a5cc2; --pos:#006300; --neg:#c53030;
  --div-neg:#e34948; --div-mid:#f0efec; --div-pos:#2a78d6; --neg-line:#e34948; color-scheme: light; }
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) {
  --page:#0d0d0d; --surface:#1a1a19; --surface-2:#232321; --ink:#f0efec; --ink-2:#c3c2b7; --muted:#898781;
  --grid:#2c2c2a; --axis:#383835; --border:rgba(255,255,255,.10); --series-1:#3987e5; --series-2:#b18be8; --pos:#0ca30c; --neg:#e66767;
  --div-neg:#e66767; --div-mid:#383835; --div-pos:#3987e5; --neg-line:#e66767; color-scheme: dark; } }
:root[data-theme="dark"] { --page:#0d0d0d; --surface:#1a1a19; --surface-2:#232321; --ink:#f0efec; --ink-2:#c3c2b7;
  --muted:#898781; --grid:#2c2c2a; --axis:#383835; --border:rgba(255,255,255,.10); --series-1:#3987e5; --series-2:#b18be8; --pos:#0ca30c;
  --neg:#e66767; --div-neg:#e66767; --div-mid:#383835; --div-pos:#3987e5; --neg-line:#e66767; color-scheme: dark; }
:root[data-theme="light"] { color-scheme: light; }
* { box-sizing: border-box; }
body { margin:0; background:var(--page); color:var(--ink); font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif; }
main { max-width:1180px; margin:0 auto; padding:24px 16px 48px; }
header { display:flex; justify-content:space-between; align-items:flex-start; gap:12px; flex-wrap:wrap; margin-bottom:16px; }
h1 { font-size:22px; margin:0 0 4px; } h2 { font-size:15px; margin:0 0 10px; }
.muted { color:var(--muted); }
.card { background:var(--surface); border:1px solid var(--border); border-radius:8px; padding:16px; margin-bottom:16px; min-width:0; }
.cards { display:grid; grid-template-columns:repeat(auto-fill,minmax(150px,1fr)); gap:10px; margin-bottom:16px; }
.stat { background:var(--surface); border:1px solid var(--border); border-radius:8px; padding:10px 12px; }
.stat-label { font-size:12px; color:var(--ink-2); } .stat-value { font-size:18px; font-weight:600; font-variant-numeric:tabular-nums; }
.pos { color:var(--pos); } .neg { color:var(--neg); }
.grid-2 { display:grid; grid-template-columns:1fr 1fr; gap:16px; } @media (max-width:800px) { .grid-2 { grid-template-columns:1fr; } }
table { border-collapse:collapse; width:100%; font-variant-numeric:tabular-nums; }
th, td { padding:5px 8px; border-bottom:1px solid var(--border); text-align:left; white-space:nowrap; }
.num { text-align:right; } .kv th { color:var(--ink-2); font-weight:500; width:45%; white-space:normal; }
.kv td { white-space:normal; word-break:break-word; }
.scroll-box { max-height:360px; overflow:auto; border:1px solid var(--border); border-radius:6px; margin-bottom:10px; }
caption { text-align:left; font-weight:600; padding:0 0 8px; }
.table-wrap { max-height:560px; overflow:auto; border:1px solid var(--border); border-radius:6px; }
.table-wrap caption { position:sticky; left:0; padding:10px 8px; }
.data thead th { position:sticky; top:0; background:var(--surface-2); z-index:1; }
.data td.legs { white-space:normal; min-width:320px; }
.scroll-x { overflow-x:auto; }
.heat td.hm { text-align:center; font-size:12px; border:2px solid var(--surface); border-radius:4px;
  background:color-mix(in srgb, var(--div-pos) var(--t), var(--div-mid)); color:var(--ink); }
.heat td.hm.neg { background:color-mix(in srgb, var(--div-neg) var(--t), var(--div-mid)); }
.heat td.hm small { display:block; color:var(--ink-2); font-size:10px; }
.heat td.empty { background:none; color:var(--muted); }
.chart { position:relative; } .chart svg { width:100%; height:auto; display:block; }
.grid { stroke:var(--grid); stroke-width:1; } .axis { stroke:var(--axis); stroke-width:1; }
.tick { fill:var(--muted); font-size:11px; }
.line { fill:none; stroke-width:2; stroke-linejoin:round; }
.area { fill:var(--div-neg); opacity:.25; }
.bar.pos { fill:var(--div-pos); } .bar.neg { fill:var(--div-neg); } .bar.hover { opacity:.75; }
.cross { stroke:var(--axis); stroke-width:1; }
.tip { position:absolute; pointer-events:none; background:var(--surface); color:var(--ink); border:1px solid var(--border);
  border-radius:6px; padding:6px 9px; font-size:12px; box-shadow:0 2px 8px rgba(0,0,0,.15); white-space:nowrap; z-index:2; }
pre { overflow:auto; font-size:12px; background:var(--surface-2); padding:10px; border-radius:6px; }
button { font:inherit; background:var(--surface-2); color:var(--ink); border:1px solid var(--border); border-radius:6px; padding:5px 10px; cursor:pointer; }
button:focus-visible, summary:focus-visible { outline:2px solid var(--series-1); outline-offset:2px; }
footer { color:var(--muted); font-size:12px; margin-top:24px; }
"""

SCRIPT = """
document.getElementById("theme").addEventListener("click", () => {
  const r = document.documentElement, dark = getComputedStyle(r).colorScheme.includes("dark");
  r.dataset.theme = dark ? "light" : "dark";
});
for (const box of document.querySelectorAll(".chart")) {
  const data = JSON.parse(box.querySelector("script").textContent);
  const svg = box.querySelector("svg"), tip = box.querySelector(".tip"), cross = svg.querySelector(".cross");
  const bars = [...svg.querySelectorAll(".bar")];
  const vb = svg.viewBox.baseVal;
  svg.addEventListener("mousemove", (ev) => {
    const rect = svg.getBoundingClientRect(), x = (ev.clientX - rect.left) / rect.width * vb.width;
    let i = 0, best = Infinity;
    data.xs.forEach((v, k) => { const dd = Math.abs(v - x); if (dd < best) { best = dd; i = k; } });
    tip.innerHTML = data.tips[i];
    tip.hidden = false;
    const px = data.xs[i] / vb.width * rect.width;
    tip.style.left = Math.min(Math.max(px + 12, 0), rect.width - tip.offsetWidth) + "px";
    tip.style.top = "8px";
    if (data.kind === "line") { cross.setAttribute("x1", data.xs[i]); cross.setAttribute("x2", data.xs[i]); cross.setAttribute("visibility", "visible"); }
    bars.forEach((b, k) => b.classList.toggle("hover", k === i));
  });
  svg.addEventListener("mouseleave", () => { tip.hidden = true; cross.setAttribute("visibility", "hidden"); bars.forEach((b) => b.classList.remove("hover")); });
}
"""


def build_html(r: ReportData) -> str:
    m, days = r.metrics, r.days
    cards = "".join(f'<div class="stat"><div class="stat-label">{e(label)}</div><div class="stat-value {tone(m.get(key)) if kind in ("inr", "pct") or key == "total_pnl" else ""}">'
                    f'{e(number(m.get(key), kind))}</div></div>'
                    for key in CARD_KEYS for k, label, kind in METRIC_ROWS if k == key)
    labels = days["date"].tolist()
    cum = line_chart(labels, days["cumulative"].tolist(), "Cumulative P&L", compact, inr)
    has_capital = bool((days["capital"] > 0).any())
    equity = line_chart(labels, days["equity"].tolist(), "Equity", compact, inr, color="var(--series-2)", zero=False) if has_capital else ""
    dd_series = days["drawdown_pct"] if has_capital else days["drawdown"]
    dd_title = "Drawdown %" if has_capital else "Drawdown"
    dd = line_chart(labels, dd_series.fillna(0.0).tolist(), dd_title, (lambda t: f"{t:g}%") if has_capital else compact,
                    pct if has_capital else inr, area=True)
    equity_section = (f'<section class="card"><h2>Equity</h2>{cum}<p class="muted">Cumulative P&amp;L.'
                      + (" Capital changes with the lot size, so equity (capital + P&amp;L, below) steps at each change.</p>" + equity if has_capital else "</p>")
                      + f'<h2 style="margin-top:12px">{dd_title}</h2>{dd}</section>')
    bars = ""
    if has_capital:
        daily_tips = [f"{e(d)}<br><b>{e(pct(x))}</b> · {e(inr(p))}" for d, x, p in zip(labels, days["roi_pct"], days["pnl"])]
        bars += (f"<section class='card'><h2>Daily return %</h2><p class='muted'>P&amp;L ÷ that day's capital; hover a bar for the ₹ P&amp;L.</p>"
                 f"{bar_chart(labels, days['roi_pct'].tolist(), 'Daily return %', daily_tips)}</section>")
        bars += _roi_bars(r.monthly, "month", "Monthly ROI %", "P&L ÷ that month's average capital; hover a bar for the ₹ P&L.")
        bars += _roi_bars(r.weekly, "week", "Weekly ROI %", "P&L ÷ that week's average capital; hover a bar for the ₹ P&L.")
        bars += _roi_bars(r.yearly, "year", "Yearly ROI %", "P&L ÷ that year's average capital; hover a bar for the ₹ P&L.")
    metrics_rows = [(label, number(m.get(key), kind)) for key, label, kind in METRIC_ROWS if key in m]
    yearly_rows = [[y, p, roi, d, w] for y, p, roi, d, w in zip(r.yearly["year"], r.yearly["pnl"], r.yearly["roi_pct"], r.yearly["days"], r.yearly["win_rate"])]
    yearly = _data_table("Yearly summary", [("Year", ""), ("P&L", "inr"), ("ROI", "pct"), ("Days", "int"), ("Day win rate", "pct")], yearly_rows)
    params = _kv(list(flatten(r.strategy)))
    strategy_block = (f"<section class='card'><h2>Strategy parameters</h2><div class='scroll-box' tabindex='0' aria-label='Strategy parameters'>{params}</div><details><summary>JSON</summary><pre>{e(strategy_json(r.strategy))}</pre>"
                      f"</details></section>") if r.strategy else ""
    day_rows = [[d.date, d.expiry if isinstance(d.expiry, str) else "", "" if d.dte is None or (isinstance(d.dte, float) and math.isnan(d.dte)) else int(d.dte),
                 d.entries, d.pnl, d.capital if d.capital > 0 else None, d.roi_pct, d.intraday_max_dd, d.worst_pct, d.cumulative,
                 d.equity, d.drawdown, d.drawdown_pct, "hit" if bool(d.limit_hit) else ""] for d in days.itertuples()]
    day_table = _data_table(f"Day-wise P&L ({len(days):,} days)", [("Date", ""), ("Expiry", ""), ("DTE", ""), ("Entries", "int"), ("P&L", "inr"),
                            ("Capital", "inr"), ("ROI", "pct"), ("Intraday worst", "inr"), ("Worst %", "pct"), ("Cumulative", "inr"),
                            ("Equity", "inr"), ("Drawdown", "inr"), ("Drawdown %", "pct"), ("Daily limit", "")], day_rows)
    t = r.trades
    trade_rows = [[x.entry_id, x.date, x.symbol, "" if x.structure is None or (isinstance(x.structure, float) and math.isnan(x.structure)) else int(x.structure) + 1,
                   _ts(x.signal_ts), _ts(x.fill_ts), _ts(x.exit_ts), x.legs, x.net_credit, (x.exit_reason or "").replace("_", " "), x.gross_pnl, x.costs, x.net_pnl,
                   x.flags or ""] for x in t.itertuples()]
    trade_table = _data_table(f"Trades ({len(t):,} entries)", [("#", ""), ("Date", ""), ("Symbol", ""), ("Structure", ""), ("Signal", ""), ("Fill", ""),
                              ("Exit", ""), ("Legs", ""), ("Net credit", "inr"), ("Exit reason", ""), ("Gross", "inr"), ("Costs", "inr"), ("Net P&L", "inr"),
                              ("Flags", "")], trade_rows).replace("<td>SELL", '<td class="legs">SELL').replace("<td>BUY", '<td class="legs">BUY')
    extra = ""
    for caption, frame in r.extra.items():
        if frame is None or frame.empty:
            continue
        cols = [(str(c).replace("_", " ").capitalize(), "num2" if pd.api.types.is_float_dtype(frame[c]) else "") for c in frame.columns]
        extra += _data_table(f"{caption} ({len(frame):,})", cols, frame.astype(object).where(frame.notna(), None).values.tolist())
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(r.kind)} · {e(r.title)}</title>
<style>{CSS}</style></head>
<body><main>
<header><div><h1>{e(r.title)}</h1><div class="muted">{e(r.kind)} · {e(r.period)}</div></div>
<button type="button" id="theme">Toggle dark / light</button></header>
<div class="cards">{cards}</div>
{equity_section}
{bars}
{_heatmap(r)}
<div class="grid-2"><section class="card"><h2>Run</h2>{_kv(r.info + [("Generated", r.generated)])}</section>
<section class="card"><h2>All metrics</h2>{_kv(metrics_rows, numeric=True)}</section>
</div>
{yearly}
{strategy_block}
{extra}
{day_table}
{trade_table}
<footer>Generated {e(r.generated)} by Quant Terminal.</footer>
</main>
<script>{SCRIPT}</script>
</body></html>"""

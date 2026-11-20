"""Cross-check: the vectorised engine must equal an independent minute-by-minute simulation."""
from __future__ import annotations

from collections import defaultdict

import numpy as np
import pandas as pd
import pytest

from app import black76
from app.config import DEFAULT_COST_RATES, lot_size
from app.engine import run_backtest
from conftest import base_strategy, random_market, write_bars

BUY, SELL = DEFAULT_COST_RATES["options"]["buy"] / 100, DEFAULT_COST_RATES["options"]["sell"] / 100


def slip(price, is_buy, pct, minimum):
    amount = max(price * pct / 100, minimum)
    return price + amount if is_buy else max(price - amount, 0.0)


class Leg:
    def __init__(self, row, entry_id):
        self.entry_id, self.kind, self.strike, self.qty = entry_id, row.type, row.strike, row.qty
        self.is_buy = row.action == "BUY"
        self.sign = 1 if self.is_buy else -1
        self.entry = row.entry_price
        self.fill = pd.Timestamp(row.entry_ts)
        self.exit, self.exit_raw, self.exit_time, self.reason = None, None, None, None


def reference(options, spot, trades, legs, cfg):
    """Replay the engine's entries with a plain loop and return net P&L per entry."""
    bars = {(r.ts, r.strike, r.opt_type): r for r in options.drop_duplicates(["ts", "strike", "opt_type"], keep="last").itertuples()}
    spot_at = dict(zip(spot.ts, spot.close))
    grouped = defaultdict(list)
    for row in legs.itertuples():
        grouped[row.entry_id].append(Leg(row, row.entry_id))
    entries = [(t.entry_id, pd.Timestamp(t.fill_ts), t.date, t.expiry, grouped[t.entry_id]) for t in trades.itertuples()]
    results, cancelled = {}, set()
    pct, minimum = cfg["slippage_pct"], cfg["slippage_min"]

    for day in sorted({e[2] for e in entries}):
        today = [e for e in entries if e[2] == day]
        minutes = pd.date_range(f"{day} 09:15", f"{day} 15:29", freq="min")
        last = {}
        pending = {}
        limit_hit = False
        exit_time = pd.Timestamp(f"{day} {cfg['exit_at']}") if cfg["exit_at"] else None

        def value(leg, mark):
            return leg.sign * (mark - leg.entry) * leg.qty

        def cost(price, qty, is_buy):
            return price * qty * (BUY if is_buy else SELL)

        for t in minutes:
            bar_of = {}
            for entry in today:
                for leg in entry[4]:
                    bar_of[(leg.strike, leg.kind)] = bars.get((t, leg.strike, leg.kind))
            for key, bar in bar_of.items():
                if bar is not None:
                    pass

            def close_leg(leg, reason, price, scheduled=True):
                leg.exit_raw, leg.exit_time, leg.reason = price, t, reason
                leg.exit = slip(price, not leg.is_buy, pct, minimum)

            for entry_id, start, _, _, parts in today:
                if entry_id in cancelled:
                    continue
                for leg in parts:
                    bar = bar_of[(leg.strike, leg.kind)]
                    known = last.get((leg.strike, leg.kind), leg.entry)
                    if leg.exit is None and entry_id in pending and t >= pending[entry_id][0]:
                        close_leg(leg, pending[entry_id][1], bar.open if bar is not None else known)
                    if leg.exit is None and exit_time is not None and t == exit_time and t >= start:
                        close_leg(leg, "time", bar.open if bar is not None else known)
                if cfg["stop"] == "per_leg" and t >= start and (exit_time is None or t < exit_time):
                    for leg in parts:
                        bar = bar_of[(leg.strike, leg.kind)]
                        level = leg.entry * cfg["multiplier"]
                        if leg.exit is None and not leg.is_buy and bar is not None and bar.high >= level:
                            close_leg(leg, "stop", bar.open if bar.open >= level else level)
                    sells = [l for l in parts if not l.is_buy]
                    if sells and all(l.exit is not None for l in sells):
                        final = max(l.exit_time for l in sells)
                        if final < t:
                            for leg in parts:
                                bar = bar_of[(leg.strike, leg.kind)]
                                if leg.exit is None:
                                    close_leg(leg, "stop", bar.open if bar is not None else last.get((leg.strike, leg.kind), leg.entry))

            for key, bar in bar_of.items():
                if bar is not None:
                    last[key] = bar.close

            next_minute = t + pd.Timedelta(minutes=1)
            for entry_id, start, _, _, parts in today:
                if entry_id in cancelled or t < start or entry_id in pending or all(l.exit is not None for l in parts):
                    continue
                if t == minutes[-1] or (exit_time is not None and t >= exit_time - pd.Timedelta(minutes=1)):
                    continue
                def mark(l):
                    return l.exit_raw if l.exit is not None else last.get((l.strike, l.kind), l.entry)
                sold = sum(mark(l) * l.qty for l in parts if not l.is_buy)
                base = sum(l.entry * l.qty for l in parts if not l.is_buy)
                if cfg["stop"] == "combined" and sold >= cfg["multiplier"] * base:
                    pending[entry_id] = (next_minute, "stop")
                elif cfg["target_k"] is not None and sold <= cfg["target_k"] * base:
                    pending[entry_id] = (next_minute, "target")

            if cfg["limit"] and not limit_hit:
                total = 0.0
                for entry_id, start, _, _, parts in today:
                    if entry_id in cancelled:
                        continue
                    for leg in parts:
                        if t < leg.fill:
                            continue
                        total -= cost(leg.entry, leg.qty, leg.is_buy)
                        if leg.exit is not None and leg.exit_time <= t:
                            total += value(leg, leg.exit) - cost(leg.exit, leg.qty, not leg.is_buy)
                        else:
                            total += value(leg, last.get((leg.strike, leg.kind), leg.entry))
                if total <= -cfg["limit"]:
                    limit_hit = True
                    for entry_id, start, _, _, parts in today:
                        if start > t:
                            cancelled.add(entry_id)
                        elif entry_id not in pending:
                            pending[entry_id] = (next_minute, "daily_limit")

        for entry_id, start, _, expiry, parts in today:
            if entry_id in cancelled:
                continue
            underlying = spot_at[pd.Timestamp(f"{day} 15:29")]
            net = 0.0
            for leg in parts:
                net -= cost(leg.entry, leg.qty, leg.is_buy)
                if leg.exit is None:
                    leg.exit = max(underlying - leg.strike, 0.0) if leg.kind == "CE" else max(leg.strike - underlying, 0.0)
                    leg.reason = "expiry"
                else:
                    net -= cost(leg.exit, leg.qty, not leg.is_buy)
                net += value(leg, leg.exit)
            results[entry_id] = net
    return results, cancelled


CONFIGS = [
    {"stop": "none", "multiplier": None, "target_k": None, "exit_at": None, "limit": None, "slippage_pct": 0.0, "slippage_min": 0.0},
    {"stop": "per_leg", "multiplier": 1.5, "target_k": None, "exit_at": None, "limit": None, "slippage_pct": 1.0, "slippage_min": 0.05},
    {"stop": "per_leg", "multiplier": 2.0, "target_k": 0.5, "exit_at": "15:00", "limit": None, "slippage_pct": 0.5, "slippage_min": 0.05},
    {"stop": "combined", "multiplier": 1.3, "target_k": 0.6, "exit_at": None, "limit": None, "slippage_pct": 0.0, "slippage_min": 0.05},
    {"stop": "per_leg", "multiplier": 1.4, "target_k": None, "exit_at": None, "limit": 20000.0, "slippage_pct": 1.0, "slippage_min": 0.05},
    {"stop": "none", "multiplier": None, "target_k": None, "exit_at": "14:30", "limit": 8000.0, "slippage_pct": 0.2, "slippage_min": 0.05},
]


@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("cfg", CONFIGS, ids=[f"cfg{i}" for i in range(len(CONFIGS))])
def test_engine_matches_minute_loop(workspace, seed, cfg):
    day = "2026-03-03"
    options, spot = random_market(seed * 13 + 7, [day], day, gap_rate=0.04)
    write_bars(workspace, "NIFTY", options, spot)
    capital = 1_000_000.0
    strategy = base_strategy(
        capital=capital,
        schedule=[{"start": "09:20", "end": "11:00", "every_min": 20}, {"start": "12:00", "end": "13:30", "every_min": 30}],
        legs={"preset": "custom", "list": [
            {"action": "SELL", "type": "CE", "lots": 2, "strike": {"rule": "delta", "delta": 20, "tolerance": 10}},
            {"action": "SELL", "type": "PE", "lots": 2, "strike": {"rule": "delta", "delta": 20, "tolerance": 10}},
            {"action": "BUY", "type": "CE", "lots": 1, "strike": {"rule": "atm_points", "points": 500}},
            {"action": "BUY", "type": "PE", "lots": 1, "strike": {"rule": "atm_points", "points": 500}}]},
        stop={"mode": cfg["stop"], "multiplier": cfg["multiplier"]},
        target={"mode": "combined_decay", "k": cfg["target_k"]} if cfg["target_k"] else {"mode": "none"},
        exit={"intraday_at": cfg["exit_at"]} if cfg["exit_at"] else {"hold": "to_expiry"},
        daily_limit={"max_loss_pct": 100.0 * cfg["limit"] / capital if cfg["limit"] else None},
        costs={"slippage_pct": cfg["slippage_pct"], "slippage_min_points": cfg["slippage_min"]},
    )
    result = run_backtest(strategy, day, day)
    trades, legs = result["trades"], result["legs"]
    assert not trades.empty

    # Entry fills: first open after the signal, with slippage against the trade.
    frame = options.drop_duplicates(["ts", "strike", "opt_type"], keep="last").set_index(["ts", "strike", "opt_type"]).sort_index()
    for row in legs.itertuples():
        raw = frame.loc[(pd.Timestamp(row.entry_ts), row.strike, row.type), "open"]
        assert row.entry_price == pytest.approx(slip(raw, row.action == "BUY", cfg["slippage_pct"], cfg["slippage_min"]), abs=1e-3)

    # Without a limit, every entry must equal the independent replay.
    if not cfg["limit"]:
        replayed, _ = reference(options, spot, trades, legs, cfg)
        for trade in trades.itertuples():
            assert trade.net_pnl == pytest.approx(replayed[trade.entry_id], abs=0.5), f"entry {trade.entry_id}"
    # The day's marked P&L must always reconcile with the sum of closed trades.
    assert result["daily"].pnl.sum() == pytest.approx(trades.net_pnl.sum(), abs=1.0)
    assert (trades.gross_pnl - trades.costs - trades.net_pnl).abs().max() < 0.02


def test_daily_limit_matches_minute_loop(workspace):
    day = "2026-03-03"
    tested = 0
    for seed in range(12):
        options, spot = random_market(seed + 200, [day], day, vol=0.28, gap_rate=0.02)
        write_bars(workspace, "NIFTY", options, spot)
        cfg = {"stop": "none", "multiplier": None, "target_k": None, "exit_at": None, "limit": None, "slippage_pct": 0.0, "slippage_min": 0.0}
        strategy = base_strategy(capital=1_000_000.0, schedule=[{"start": "09:20", "end": "14:00", "every_min": 40}],
                                 costs={"slippage_pct": 0.0, "slippage_min_points": 0.0})
        free = run_backtest(strategy, day, day)
        worst = free["daily"].intraday_max_dd.iloc[0]
        if worst > -3000:
            continue
        loss = abs(worst) * 0.6
        limited = run_backtest({**strategy, "daily_limit": {"max_loss_pct": 100.0 * loss / 1_000_000.0}}, day, day)
        replayed, cancelled = reference(options, spot, free["trades"], free["legs"], {**cfg, "limit": loss})
        kept = free["trades"][~free["trades"].entry_id.isin(cancelled)]
        assert len(limited["trades"]) == len(kept)
        assert limited["trades"].net_pnl.sum() == pytest.approx(sum(replayed[i] for i in kept.entry_id), abs=2.0)
        assert bool(limited["daily"].limit_hit.iloc[0])
        tested += 1
    assert tested >= 3


def test_delta_selection_matches_brute_force(workspace):
    day = "2026-03-03"
    options, spot = random_market(99, [day], day, gap_rate=0.0)
    write_bars(workspace, "NIFTY", options, spot)
    strategy = base_strategy(schedule=[{"start": "09:30", "end": "14:30", "every_min": 60}], legs={"preset": "custom", "list": [
        {"action": "SELL", "type": "CE", "lots": 1, "strike": {"rule": "delta", "delta": 15, "tolerance": None}}]})
    result = run_backtest(strategy, day, day)
    assert len(result["trades"]) == 6
    for trade, leg in zip(result["trades"].itertuples(), result["legs"].itertuples()):
        at = pd.Timestamp(trade.signal_ts)
        chain = options[(options.ts == at) & (options.opt_type == "CE")].sort_values("strike")
        puts = options[(options.ts == at) & (options.opt_type == "PE")].sort_values("strike")
        merged = chain.merge(puts, on="strike", suffixes=("_c", "_p"))
        gaps = (merged.close_c - merged.close_p).abs().to_numpy()
        nearest = np.argsort(gaps, kind="stable")[:3]
        forward = float(np.median(merged.strike.to_numpy()[nearest] + merged.close_c.to_numpy()[nearest] - merged.close_p.to_numpy()[nearest]))
        close_at = pd.Timestamp(f"{day} 15:30")
        years = (close_at - (at + pd.Timedelta(minutes=1))).total_seconds() / (365 * 86400)
        vols = black76.implied_vol(chain.close.to_numpy(), forward, chain.strike.to_numpy(), years, True)
        deltas = black76.delta(forward, chain.strike.to_numpy(), years, vols, True)
        distance = np.abs(deltas * 100 - 15)
        assert leg.strike == chain.strike.to_numpy()[int(np.nanargmin(distance))]


def test_positional_trade_spans_days_and_uses_lot_size_of_expiry(workspace):
    days = ["2026-03-02", "2026-03-03", "2026-03-04"]
    options, spot = random_market(5, days, days[-1], gap_rate=0.01)
    write_bars(workspace, "NIFTY", options, spot)
    strategy = base_strategy(entry_days={"calendar_days_before_expiry": 2})
    result = run_backtest(strategy, days[0], days[-1])
    assert len(result["trades"]) == 1
    trade = result["trades"].iloc[0]
    assert trade["date"] == days[0] and trade["exit_ts"].startswith(days[-1])
    assert result["legs"].qty.iloc[0] == lot_size("NIFTY", days[-1])
    assert len(result["daily"]) == 3
    assert result["daily"].pnl.sum() == pytest.approx(trade["net_pnl"], abs=1.0)


def test_days_without_entries_count_in_performance_statistics(workspace):
    days = ["2026-03-02", "2026-03-03"]
    write_bars(workspace, "NIFTY", *random_market(8, days, days[-1]))
    result = run_backtest(base_strategy(), days[0], days[-1])
    assert result["daily"].date.tolist() == days
    assert result["daily"].pnl.iloc[0] == 0 and result["daily"].entries.tolist() == [0, 1]
    assert result["metrics"]["days"] == 2


def test_two_symbols_sharing_an_expiry_split_size_and_capital(workspace):
    day = "2026-03-03"
    for symbol, seed in (("NIFTY", 3), ("SENSEX", 4)):
        write_bars(workspace, symbol, *random_market(seed, [day], day))
    strategy = base_strategy(capital=None, margin_per_qty=3000.0, multi_symbol="portfolio",
                             extra_symbols=[{"data_source": "sensex_meru", "margin_per_qty": 10000.0}])
    result = run_backtest(strategy, day, day)
    legs = result["legs"]
    assert set(legs.symbol) == {"NIFTY", "SENSEX"}
    assert legs[legs.symbol == "NIFTY"].qty.iloc[0] == pytest.approx(65 * 0.5)
    assert legs[legs.symbol == "SENSEX"].qty.iloc[0] == pytest.approx(20 * 0.5)
    expected = 3000.0 * 65 * 2 * 0.5 + 10000.0 * 20 * 2 * 0.5
    assert result["daily"].capital.iloc[0] == pytest.approx(expected)

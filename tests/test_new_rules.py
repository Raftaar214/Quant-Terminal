"""Moved stop, delta exit, ORB, premium trigger, margins and code strategies."""
from __future__ import annotations

import sys

import pandas as pd
import pytest

from app import code_runner
from app.engine import run_backtest
from app.marketdata import DataNotFound
from app.strategy_spec import SpecError, parse_strategy
from conftest import base_strategy, flat_market, session, write_bars

DAY = "2026-03-03"
ZERO = {"equity_delivery": {"buy": 0, "sell": 0}, "futures": {"buy": 0, "sell": 0}, "options": {"buy": 0, "sell": 0}}


def run(strategy, **kw):
    return run_backtest(strategy, DAY, DAY, rates=kw.pop("rates", ZERO), **kw)


def price(options, strike, kind, start, end=None, **values):
    mask = (options.strike == strike) & (options.opt_type == kind) & (options.ts >= pd.Timestamp(f"{DAY} {start}"))
    if end:
        mask &= options.ts <= pd.Timestamp(f"{DAY} {end}")
    for name, value in values.items():
        options.loc[mask, name] = value


def flat(options, strike, kind, start, value, end=None):
    price(options, strike, kind, start, end, open=value, high=value, low=value, close=value)


def spot_path(spot, start, value, end=None):
    mask = spot.ts >= pd.Timestamp(f"{DAY} {start}")
    if end:
        mask &= spot.ts <= pd.Timestamp(f"{DAY} {end}")
    spot.loc[mask, ["open", "high", "low", "close"]] = value


def test_moved_stop_moves_to_cost_after_decay(workspace):
    options, spot = flat_market()
    flat(options, 25000, "CE", "10:00", 60.0, "10:30")
    flat(options, 25000, "CE", "10:31", 100.0)
    write_bars(workspace, "NIFTY", options, spot)
    legs = run(base_strategy(stop={"mode": "per_leg", "multiplier": 2.0, "move_after_decay_pct": 30, "move_to_pct": 100}))["legs"]
    ce = legs[legs.type == "CE"].iloc[0]
    assert (ce.reason, ce.exit_price, ce.exit_ts) == ("moved_stop", 100.0, f"{DAY}T10:31")
    assert legs[legs.type == "PE"].reason.iloc[0] == "expiry"


def test_moved_stop_is_not_active_on_the_bar_that_decayed(workspace):
    options, spot = flat_market()
    flat(options, 25000, "CE", "10:00", 60.0)
    price(options, 25000, "CE", "10:00", "10:00", open=100.0, high=105.0)
    write_bars(workspace, "NIFTY", options, spot)
    legs = run(base_strategy(stop={"mode": "per_leg", "multiplier": 2.0, "move_after_decay_pct": 30, "move_to_pct": 100}))["legs"]
    assert legs[legs.type == "CE"].reason.iloc[0] == "expiry"


def test_moved_stop_does_not_fire_without_decay(workspace):
    options, spot = flat_market()
    write_bars(workspace, "NIFTY", options, spot)
    legs = run(base_strategy(stop={"mode": "per_leg", "multiplier": 2.0, "move_after_decay_pct": 30, "move_to_pct": 100}))["legs"]
    assert set(legs.reason) == {"expiry"}


def test_delta_level_exit_closes_only_that_leg_at_next_open(workspace):
    options, spot = flat_market()
    options["delta"] = options.opt_type.map({"CE": 0.2, "PE": -0.2})
    price(options, 25000, "CE", "11:00", delta=0.35)
    flat(options, 25000, "CE", "11:01", 130.0)
    write_bars(workspace, "NIFTY", options, spot)
    legs = run(base_strategy(delta_exit={"mode": "level", "level": 30}))["legs"]
    ce = legs[legs.type == "CE"].iloc[0]
    assert (ce.reason, ce.exit_ts, ce.exit_price) == ("delta", f"{DAY}T11:01", 130.0)
    assert legs[legs.type == "PE"].reason.iloc[0] == "expiry"


def test_delta_multiple_uses_entry_delta(workspace):
    options, spot = flat_market()
    options["delta"] = options.opt_type.map({"CE": 0.2, "PE": -0.2})
    price(options, 25000, "PE", "12:00", delta=-0.39)
    price(options, 25000, "PE", "12:30", delta=-0.41)
    write_bars(workspace, "NIFTY", options, spot)
    legs = run(base_strategy(delta_exit={"mode": "multiple", "multiple": 2.0}))["legs"]
    assert legs[legs.type == "PE"].exit_ts.iloc[0] == f"{DAY}T12:31"


def orb(**changes):
    block = {"range_start": "09:15", "range_minutes": 15, "instrument": "short_option", "strike": {"rule": "atm_offset", "n": 0}, "lots": 1,
             "last_entry": "14:30", "exit_time": "15:15", "max_trades_per_day": 1}
    block.update(changes)
    return base_strategy(orb=block, entry_days={"dte": []})


def breakout_market():
    options, spot = flat_market()
    spot_path(spot, "09:15", 25000.0, "09:29")
    spot.loc[spot.ts == pd.Timestamp(f"{DAY} 09:20"), "high"] = 25020.0
    spot.loc[spot.ts == pd.Timestamp(f"{DAY} 09:25"), "low"] = 24980.0
    spot_path(spot, "10:00", 25030.0, "10:59")
    return options, spot


def test_orb_short_option_sells_put_on_upside_breakout_next_bar(workspace):
    options, spot = breakout_market()
    write_bars(workspace, "NIFTY", options, spot)
    result = run(orb())
    leg, trade = result["legs"].iloc[0], result["trades"].iloc[0]
    assert (leg.action, leg.type, leg.entry_ts) == ("SELL", "PE", f"{DAY}T10:01")
    assert trade["signal_ts"] == f"{DAY}T10:00" and trade["exit_reason"] == "time" and trade["exit_ts"] == f"{DAY}T15:15"


def test_orb_signal_stop_and_daily_trade_limit(workspace):
    options, spot = breakout_market()
    spot_path(spot, "11:00", 24970.0, "11:30")
    spot_path(spot, "11:31", 25040.0)
    write_bars(workspace, "NIFTY", options, spot)
    result = run(orb(signal_stop="range_other_side"))
    assert len(result["trades"]) == 1
    assert result["trades"].exit_reason.iloc[0] == "stop" and result["trades"].exit_ts.iloc[0] == f"{DAY}T11:01"


def test_orb_reverses_on_opposite_breakout(workspace):
    options, spot = breakout_market()
    spot_path(spot, "11:00", 24970.0)
    write_bars(workspace, "NIFTY", options, spot)
    result = run(orb(reverse_on_opposite=True, max_trades_per_day=2))
    assert result["trades"].exit_reason.tolist() == ["reverse", "time"]
    assert result["legs"].type.tolist() == ["PE", "CE"]


def test_orb_future_uses_futures_costs_and_requires_futures_data(workspace):
    options, spot = breakout_market()
    write_bars(workspace, "NIFTY", options, spot)
    with pytest.raises(DataNotFound, match="Data not found") as caught:
        run(orb(instrument="future"))
    assert "futures candles" in caught.value.missing[0]
    (workspace / "data/futures/NIFTY").mkdir(parents=True)
    future = spot.copy()
    future[["open", "high", "low", "close"]] += 50.0
    future.to_parquet(workspace / "data/futures/NIFTY/f.parquet", index=False)
    rates = {"futures": {"buy": 0.004525, "sell": 0.054685}, "options": {"buy": 9, "sell": 9}}
    leg = run(orb(instrument="future"), rates=rates)["legs"].iloc[0]
    assert (leg.action, leg.type, leg.entry_price) == ("BUY", "FUT", 25080.0)
    expected = 25080.0 * 65 * 0.00004525 + leg.exit_price * 65 * 0.00054685
    assert leg.costs == pytest.approx(expected, abs=0.02)


def test_premium_trigger_sells_on_rise_from_low(workspace):
    options, spot = flat_market()
    flat(options, 25000, "CE", "09:40", 70.0, "09:59")
    flat(options, 25000, "PE", "09:40", 70.0, "09:59")
    flat(options, 25000, "CE", "10:00", 80.0)
    flat(options, 25000, "PE", "10:00", 80.0)
    write_bars(workspace, "NIFTY", options, spot)
    strategy = base_strategy(premium_trigger={"rise_from_low_pct": 10, "max_sales": 3}, schedule=[{"start": "09:30", "end": "13:30", "every_min": 1}], exit={"intraday_at": "15:15"})
    trades = run(strategy)["trades"]
    assert trades.signal_ts.tolist() == [f"{DAY}T10:00"]


def test_margin_per_structure_and_lot_capital(workspace):
    write_bars(workspace, "NIFTY", *flat_market())
    by_structure = base_strategy(capital=None, margin_per_structure=[280000.0])
    assert run(by_structure)["daily"].capital.iloc[0] == 280000.0
    by_lot = base_strategy(capital=None, margin_per_lot=500000.0, lots_per_entry=2)
    assert run(by_lot)["daily"].capital.iloc[0] == 1000000.0


@pytest.mark.parametrize("change,text", [
    ({"gift_flow": {"lots": [5]}}, "GIFT"), ({"stop": {"mode": "per_leg", "multiplier": 2, "move_after_decay_pct": 30}}, "Moved stop"),
    ({"delta_exit": {"mode": "level"}}, "Delta exit level"), ({"orb": {"instrument": "bond"}}, "ORB instrument"),
    ({"premium_trigger": {"rise_from_low_pct": 0}}, "rise from low"), ({"code": {"file": "..\\evil.py"}}, "code file"),
])
def test_invalid_new_settings_are_rejected(change, text):
    with pytest.raises(SpecError, match=text):
        parse_strategy(base_strategy(**change))


PROGRAM = """
import sys
params = {}
def send(text):
    print(text, flush=True)
for raw in sys.stdin:
    p = raw.split()
    if p[0] == 'PARAM': params[p[1]] = p[2]
    elif p[0] == 'BAR':
        if p[1] == params['entry']:
            send('STRIKE atm 0 CE'); strike = sys.stdin.readline().split()[1]
            send(f'SELL CE {strike} 2'); send('ENTER'); sys.stdin.readline()
        if p[1] == '11:00': send('EXIT')
        send('NEXT')
    elif p[0] == 'STOP': break
"""


def code_strategy(name="demo.py", **params):
    return base_strategy(code={"file": name, "params": {"entry": "09:30", **params}}, entry_days={"dte": []})


def test_python_code_strategy_enters_and_exits(workspace, monkeypatch):
    monkeypatch.setenv("QT_STRATEGIES_DIR", str(workspace / "strategies"))
    write_bars(workspace, "NIFTY", *flat_market())
    code_runner.save_code("demo.py", PROGRAM)
    result = run(code_strategy())
    leg, trade = result["legs"].iloc[0], result["trades"].iloc[0]
    assert (leg.action, leg.type, leg.strike, leg.qty, leg.entry_ts) == ("SELL", "CE", 25000.0, 130.0, f"{DAY}T09:31")
    assert trade["exit_reason"] == "signal_exit" and trade["exit_ts"] == f"{DAY}T11:01"


@pytest.mark.parametrize("source,text", [
    ("raise SystemExit(3)\n", "stopped unexpectedly"),
    ("import sys\nfor l in sys.stdin:\n    print('DANCE', flush=True)\n", "unknown command"),
])
def test_broken_code_reports_a_clear_error(workspace, monkeypatch, source, text):
    monkeypatch.setenv("QT_STRATEGIES_DIR", str(workspace / "strategies"))
    write_bars(workspace, "NIFTY", *flat_market())
    code_runner.save_code("bad.py", source)
    with pytest.raises(code_runner.CodeError, match=text):
        run(code_strategy("bad.py"))


def test_standalone_script_gets_a_clear_message(workspace, monkeypatch):
    monkeypatch.setenv("QT_STRATEGIES_DIR", str(workspace / "strategies"))
    code_runner.save_code("cli.py", "import argparse\nargparse.ArgumentParser().parse_args(['--missing'])\n")
    with pytest.raises(code_runner.CodeError, match="standalone script"):
        code_runner.check_code("cli.py")


def test_ready_butterfly_code_passes_check_and_trades(workspace, monkeypatch):
    from pathlib import Path
    from conftest import random_market
    source = (Path(__file__).resolve().parents[1] / "strategies" / "code" / "templates" / "short_iron_butterfly.py").read_text(encoding="utf-8")
    monkeypatch.setenv("QT_STRATEGIES_DIR", str(workspace / "strategies"))
    code_runner.save_code("short_iron_butterfly.py", source)
    assert code_runner.check_code("short_iron_butterfly.py")["ok"]
    days = ["2026-03-02", DAY]
    write_bars(workspace, "NIFTY", *random_market(21, days, DAY, gap_rate=0.0))
    strategy = base_strategy(code={"file": "short_iron_butterfly.py", "params": {"entry_dte": "6"}}, entry_days={"dte": []})
    result = run_backtest(strategy, days[0], days[1], rates=ZERO)
    legs = result["legs"]
    assert len(result["trades"]) == 1 and len(legs) == 4
    assert sorted(zip(legs.action, legs.type)) == [("BUY", "CE"), ("BUY", "PE"), ("SELL", "CE"), ("SELL", "PE")]
    sold = legs[legs.action == "SELL"].strike
    bought = legs[legs.action == "BUY"].strike
    assert sold.nunique() == 1 and sorted(bought - sold.iloc[0]) == [-200, 200]
    assert set(legs.exit_ts) == {f"{DAY}T15:20"} and legs.entry_ts.iloc[0].startswith(days[0])


def test_hanging_code_is_stopped(workspace, monkeypatch):
    monkeypatch.setenv("QT_STRATEGIES_DIR", str(workspace / "strategies"))
    monkeypatch.setattr(code_runner, "BAR_TIMEOUT_SECONDS", 1)
    write_bars(workspace, "NIFTY", *flat_market())
    code_runner.save_code("slow.py", "import time\ntime.sleep(30)\n")
    with pytest.raises(code_runner.CodeError, match="no reply"):
        run(code_strategy("slow.py"))


@pytest.mark.parametrize("name", ["../x.py", "a b.py", "run.exe", ".py"])
def test_unsafe_code_names_are_rejected(workspace, monkeypatch, name):
    monkeypatch.setenv("QT_STRATEGIES_DIR", str(workspace / "strategies"))
    if "/" in name:
        assert code_runner.save_code(name, "x=1\n") == "x.py"
    else:
        with pytest.raises(code_runner.CodeError):
            code_runner.save_code(name, "x=1\n")


def test_missing_compiler_gives_a_clear_message(workspace, monkeypatch):
    monkeypatch.setenv("QT_STRATEGIES_DIR", str(workspace / "strategies"))
    monkeypatch.setattr(code_runner.shutil, "which", lambda tool: None)
    code_runner.save_code("demo.cpp", "int main(){}\n")
    with pytest.raises(code_runner.CodeError, match="g\\+\\+, which is not installed"):
        code_runner.build("demo.cpp")
    assert all(not item["ready"] for item in code_runner.languages() if item["id"] != "python")

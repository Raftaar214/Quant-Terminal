"""Hand-calculated scenarios for fills, exits, costs and data edge cases."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.costs import order_cost, slipped, validate_rates
from app.engine import run_backtest
from app.marketdata import DataNotFound, catalog, prepare_symbol
from app.strategy_spec import SpecError, parse_strategy
from conftest import base_strategy, flat_market, write_bars

DAY = "2026-03-03"   # lot size 65
ZERO = {"equity_delivery": {"buy": 0, "sell": 0}, "futures": {"buy": 0, "sell": 0}, "options": {"buy": 0, "sell": 0}}


def run(strategy, day=DAY, rates=ZERO, **kw):
    return run_backtest(strategy, day, day, rates=rates, **kw)


def edit(options, strike, kind, minute, **values):
    mask = (options.strike == strike) & (options.opt_type == kind) & (options.ts == pd.Timestamp(f"{DAY} {minute}"))
    for name, value in values.items():
        options.loc[mask, name] = value


def test_user_cost_rates_are_exact():
    assert order_cost(100.0, 65, True) == pytest.approx(100 * 65 * 0.00072130)
    assert order_cost(100.0, 65, False) == pytest.approx(100 * 65 * 0.00192130)
    assert order_cost(1000.0, 10, True, "futures") == pytest.approx(1000 * 10 * 0.00004525)
    assert order_cost(1000.0, 10, False, "futures") == pytest.approx(1000 * 10 * 0.00054685)
    assert order_cost(500.0, 2, True, "equity_delivery") == pytest.approx(500 * 2 * 0.00118800)
    assert order_cost(500.0, 2, False, "equity_delivery") == pytest.approx(500 * 2 * 0.00103800)


@pytest.mark.parametrize("bad", [-1, 100, "x", float("nan")])
def test_bad_cost_rates_rejected(bad):
    with pytest.raises(ValueError):
        validate_rates({"options": {"buy": bad, "sell": 0.1}})


def test_slippage_never_makes_a_sell_negative():
    assert float(slipped(0.02, False, 1.0, 0.05)) == 0.0
    assert float(slipped(100.0, True, 1.0, 0.05)) == pytest.approx(101.0)


def test_no_data_stops_with_data_not_found(workspace):
    with pytest.raises(DataNotFound) as caught:
        run(base_strategy())
    assert caught.value.message == "Data not found"
    assert any("NIFTY option candles" in item for item in caught.value.missing)
    assert any("NIFTY spot candles" in item for item in caught.value.missing)


def test_spot_missing_stops(workspace):
    options, _ = flat_market()
    (workspace / "data/options/NIFTY").mkdir(parents=True)
    options.to_parquet(workspace / "data/options/NIFTY/o.parquet")
    with pytest.raises(DataNotFound) as caught:
        run(base_strategy())
    assert caught.value.missing == ["NIFTY spot candles in data/spot"]


def test_dates_outside_data_stop(workspace):
    write_bars(workspace, "NIFTY", *flat_market())
    with pytest.raises(DataNotFound) as caught:
        run_backtest(base_strategy(), "2020-01-01", "2020-02-01", rates=ZERO)
    assert "no candles between" in caught.value.missing[0]


def test_expiry_settlement_has_no_exit_cost(workspace):
    options, spot = flat_market()
    write_bars(workspace, "NIFTY", options, spot)
    rates = {"options": {"buy": 0.07213, "sell": 0.19213}}
    result = run(base_strategy(), rates=rates)
    trade = result["trades"].iloc[0]
    assert trade.exit_reason == "expiry"
    assert trade.fill_ts == f"{DAY}T09:21"
    # Spot equals the strike, so both short ATM legs expire worthless and keep 100 each.
    assert trade.gross_pnl == pytest.approx(200 * 65)
    assert trade.costs == pytest.approx(2 * 100 * 65 * 0.0019213, abs=0.01)
    assert result["daily"].pnl.sum() == pytest.approx(trade.net_pnl, abs=0.02)


def test_signal_cannot_see_the_fill_bar(workspace):
    options, spot = flat_market()
    edit(options, 25000, "CE", "09:21", open=150.0, high=150.0, low=150.0, close=150.0)
    write_bars(workspace, "NIFTY", options, spot)
    legs = run(base_strategy())["legs"]
    assert legs[legs.type == "CE"].entry_price.iloc[0] == 150.0


def test_changing_future_prices_does_not_change_the_strike(workspace):
    options, spot = flat_market()
    later = options.ts >= pd.Timestamp(f"{DAY} 09:21")
    write_bars(workspace, "NIFTY", options, spot)
    first = run(base_strategy(legs={"preset": "custom", "list": [
        {"action": "SELL", "type": "CE", "lots": 1, "strike": {"rule": "premium", "premium": 60}}]}))["legs"].strike.iloc[0]
    changed = options.copy()
    changed.loc[later, ["open", "high", "low", "close"]] = 7.0
    write_bars(workspace, "NIFTY", changed, spot)
    second = run(base_strategy(legs={"preset": "custom", "list": [
        {"action": "SELL", "type": "CE", "lots": 1, "strike": {"rule": "premium", "premium": 60}}]}))["legs"].strike.iloc[0]
    assert first == second


def test_per_leg_stop_fills_at_stop_price(workspace):
    options, spot = flat_market()
    edit(options, 25000, "CE", "10:00", high=250.0)
    write_bars(workspace, "NIFTY", options, spot)
    legs = run(base_strategy(stop={"mode": "per_leg", "multiplier": 2.0}))["legs"]
    ce, pe = legs[legs.type == "CE"].iloc[0], legs[legs.type == "PE"].iloc[0]
    assert (ce.reason, ce.exit_price, ce.exit_ts) == ("stop", 200.0, f"{DAY}T10:00")
    assert pe.reason == "expiry"


def test_per_leg_stop_gap_fills_at_the_open(workspace):
    options, spot = flat_market()
    edit(options, 25000, "CE", "10:00", open=320.0, high=330.0, low=310.0, close=320.0)
    write_bars(workspace, "NIFTY", options, spot)
    legs = run(base_strategy(stop={"mode": "per_leg", "multiplier": 2.0}))["legs"]
    assert legs[legs.type == "CE"].exit_price.iloc[0] == 320.0


def test_stop_ignores_bars_before_the_fill(workspace):
    options, spot = flat_market()
    edit(options, 25000, "CE", "09:20", high=900.0)
    write_bars(workspace, "NIFTY", options, spot)
    legs = run(base_strategy(stop={"mode": "per_leg", "multiplier": 2.0}))["legs"]
    assert legs[legs.type == "CE"].reason.iloc[0] == "expiry"


def test_combined_stop_exits_next_bar_open(workspace):
    options, spot = flat_market()
    mask = (options.strike == 25000) & (options.opt_type == "CE") & (options.ts >= pd.Timestamp(f"{DAY} 10:00"))
    options.loc[mask, ["open", "high", "low", "close"]] = 400.0
    edit(options, 25000, "CE", "10:01", open=410.0, high=410.0, low=400.0, close=400.0)
    write_bars(workspace, "NIFTY", options, spot)
    trade = run(base_strategy(stop={"mode": "combined", "multiplier": 2.0}))
    legs = trade["legs"]
    assert set(legs.reason) == {"stop"} and set(legs.exit_ts) == {f"{DAY}T10:01"}
    assert legs[legs.type == "CE"].exit_price.iloc[0] == 410.0


def test_target_on_premium_decay(workspace):
    options, spot = flat_market()
    mask = (options.strike == 25000) & (options.ts >= pd.Timestamp(f"{DAY} 11:00"))
    options.loc[mask, ["open", "high", "low", "close"]] = 40.0
    write_bars(workspace, "NIFTY", options, spot)
    result = run(base_strategy(target={"mode": "combined_decay", "k": 0.5}))
    assert result["trades"].exit_reason.iloc[0] == "target"
    assert result["trades"].exit_ts.iloc[0] == f"{DAY}T11:01"


def test_time_exit_and_entry_after_exit_is_skipped(workspace):
    write_bars(workspace, "NIFTY", *flat_market())
    strategy = base_strategy(exit={"intraday_at": "12:00"}, schedule=[{"start": "09:20", "end": "09:20", "every_min": 1},
                                                                      {"start": "11:59", "end": "11:59", "every_min": 1}])
    result = run(strategy)
    assert len(result["trades"]) == 1 and result["trades"].exit_ts.iloc[0] == f"{DAY}T12:00"
    assert result["skips"].reason.tolist() == ["after_exit_time"]


def test_missing_fill_bar_uses_buffer_then_skips(workspace):
    options, spot = flat_market()
    gap = (options.strike == 25000) & (options.opt_type == "CE") & options.ts.isin(pd.date_range(f"{DAY} 09:21", periods=2, freq="min"))
    write_bars(workspace, "NIFTY", options[~gap], spot)
    assert run(base_strategy())["trades"].fill_ts.iloc[0] == f"{DAY}T09:23"
    gap = (options.strike == 25000) & (options.opt_type == "CE") & options.ts.isin(pd.date_range(f"{DAY} 09:21", periods=5, freq="min"))
    write_bars(workspace, "NIFTY", options[~gap], spot)
    result = run(base_strategy())
    assert result["trades"].empty
    assert result["skips"].reason.tolist() == ["no_fill"]


def test_daily_limit_closes_everything_and_blocks_new_entries(workspace):
    options, spot = flat_market()
    mask = (options.strike == 25000) & (options.opt_type == "CE") & (options.ts >= pd.Timestamp(f"{DAY} 10:00"))
    options.loc[mask, ["open", "high", "low", "close"]] = 300.0
    write_bars(workspace, "NIFTY", options, spot)
    strategy = base_strategy(capital=100000.0, daily_limit={"max_loss_pct": 5.0},
                             schedule=[{"start": "09:20", "end": "09:20", "every_min": 1}, {"start": "10:30", "end": "10:30", "every_min": 1}])
    result = run(strategy)
    assert len(result["trades"]) == 1
    assert set(result["legs"].reason) == {"daily_limit"} and set(result["legs"].exit_ts) == {f"{DAY}T10:01"}
    assert bool(result["daily"].limit_hit.iloc[0]) is True
    assert result["skips"].reason.tolist() == ["daily_limit"]
    assert result["skips"].signal_time.tolist() == ["10:30"]


def test_duplicates_bad_bars_and_end_labels_are_handled(workspace):
    options, spot = flat_market()
    duplicate = options[options.ts == pd.Timestamp(f"{DAY} 09:21")].copy()
    broken = options.copy()
    edit(broken, 25000, "PE", "09:40", high=1.0, low=500.0)
    write_bars(workspace, "NIFTY", pd.concat([broken, duplicate]), spot)
    codes = {i["code"] for i in prepare_symbol("NIFTY")["issues"]}
    assert {"duplicates", "bad_ohlc"} <= codes
    assert len(run(base_strategy())["trades"]) == 1

    options, spot = flat_market()
    options["ts"] += pd.Timedelta(minutes=1)
    spot["ts"] += pd.Timedelta(minutes=1)
    write_bars(workspace, "NIFTY", options, spot)
    manifest = prepare_symbol("NIFTY")
    assert manifest["option_shift_min"] == 1 and manifest["spot_shift_min"] == 1
    assert run(base_strategy())["trades"].fill_ts.iloc[0] == f"{DAY}T09:21"


def test_csv_with_vendor_column_names_is_read(workspace):
    options, spot = flat_market()
    frame = options.rename(columns={"ts": "datetime", "strike": "strike_price", "opt_type": "option_type", "expiry": "expiry_date"})
    frame["datetime"] = frame["datetime"].dt.strftime("%d-%m-%Y %H:%M")
    frame["expiry_date"] = frame["expiry_date"].dt.strftime("%d-%b-%Y")
    frame["option_type"] = frame["option_type"].map({"CE": "CALL", "PE": "PUT"})
    (workspace / "data/options/NIFTY").mkdir(parents=True)
    (workspace / "data/spot/NIFTY").mkdir(parents=True)
    frame.to_csv(workspace / "data/options/NIFTY/a.csv", index=False)
    spot.rename(columns={"ts": "timestamp"}).to_csv(workspace / "data/spot/NIFTY/a.csv", index=False)
    assert len(run(base_strategy())["trades"]) == 1


def test_missing_columns_named_in_error(workspace):
    options, spot = flat_market()
    write_bars(workspace, "NIFTY", options.drop(columns=["strike"]), spot)
    with pytest.raises(DataNotFound) as caught:
        run(base_strategy())
    assert "strike" in caught.value.missing[0]


def test_unrecognised_file_is_reported(workspace):
    options, _ = flat_market()
    options.to_parquet(workspace / "data/options/mystery.parquet")
    assert catalog()["unassigned_files"] and not catalog()["any_data"]


def test_truncated_expiry_closes_at_last_bar_and_is_flagged(workspace):
    options, spot = flat_market(day="2026-03-02", expiry="2026-03-03")
    write_bars(workspace, "NIFTY", options, spot)
    result = run_backtest(base_strategy(entry_days={"dte": []}), "2026-03-02", "2026-03-02", rates=ZERO)
    trade = result["trades"].iloc[0]
    assert trade["exit_reason"] == "open_at_end" and "open_at_end" in trade["flags"]


@pytest.mark.parametrize("change,text", [
    ({"gift_cr": {"entry_lots": 5}}, "GIFT"), ({"delta_exit": {"mode": "sideways"}}, "Delta exit must be"),
    ({"stop": {"mode": "per_leg", "multiplier": 1.0}}, "greater than 1"), ({"schedule": [{"start": "08:00", "end": "09:30"}]}, "outside market"),
    ({"capital": None}, "margin per quantity"), ({"exit": {}}, "exactly one"),
])
def test_invalid_strategies_are_rejected(change, text):
    with pytest.raises(SpecError, match=text):
        parse_strategy(base_strategy(**change))


def test_user_strategy_files_parse():
    for name in ("0dte-v2_v32", "0dte-v2_v38"):
        import json
        from app.config import strategies_dir
        spec = parse_strategy(json.loads((strategies_dir() / "json" / f"{name}.strategy.json").read_text(encoding="utf-8")))
        assert [s.symbol for s in spec.symbols] == ["NIFTY", "SENSEX"]
    assert parse_strategy(json.loads((strategies_dir() / "json" / "0dte-v2_v32.strategy.json").read_text(encoding="utf-8"))).units_per_day() == 192

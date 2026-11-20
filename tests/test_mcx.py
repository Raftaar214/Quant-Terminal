"""MCX instruments: session hours, backtests, any-instrument runs, broker contracts and paper trading."""
from __future__ import annotations

import gzip
import json
from datetime import datetime

import httpx
import numpy as np
import pandas as pd
import pytest

from app import paper
from app.brokers import AngelOneBroker, UpstoxBroker
from app.brokers.base import Broker, Instruments
from app.config import expiry_close, last_bar, lot_size
from app.engine import run_backtest
from app.strategy_spec import SpecError, parse_strategy
from conftest import base_strategy, flat_market, write_bars

SUMMER = "2026-07-15"     # US daylight saving: MCX closes 23:30
ZERO = {"equity_delivery": {"buy": 0, "sell": 0}, "futures": {"buy": 0, "sell": 0}, "options": {"buy": 0, "sell": 0}}


@pytest.mark.parametrize("day,bar,close", [("2026-07-15", "23:29", "23:30"), ("2026-12-15", "23:54", "23:55"),
                                           ("2026-03-07", "23:54", "23:55"), ("2026-03-08", "23:29", "23:30"),
                                           ("2026-10-31", "23:29", "23:30"), ("2026-11-01", "23:54", "23:55")])
def test_mcx_hours_follow_us_daylight_saving(day, bar, close):
    assert (last_bar("CRUDEOIL", day), expiry_close("CRUDEOIL", day)) == (bar, close)
    assert last_bar("NIFTY", day) in ("15:29", "15:39")


def test_mcx_lot_sizes():
    assert [lot_size(s, SUMMER) for s in ("CRUDEOIL", "NATURALGAS", "GOLD", "GOLDM", "SILVER", "SILVERM")] == [100, 1250, 100, 10, 30, 5]


def mcx_market(day=SUMMER, strikes=(5900, 5950, 6000, 6050, 6100), level=6000.0):
    minutes = pd.date_range(f"{day} 09:00", f"{day} {last_bar('CRUDEOIL', day)}", freq="min")
    rows = []
    for strike in strikes:
        for kind in ("CE", "PE"):
            intrinsic = max(level - strike, 0) if kind == "CE" else max(strike - level, 0)
            price = 80.0 + intrinsic
            rows.append(pd.DataFrame({"ts": minutes, "expiry": pd.Timestamp(day), "strike": strike, "opt_type": kind, "open": price, "high": price, "low": price, "close": price}))
    spot = pd.DataFrame({"ts": minutes, "open": level, "high": level, "low": level, "close": level})
    return pd.concat(rows, ignore_index=True), spot


def crude(**changes):
    return base_strategy(data_source="crudeoil", underlying="CRUDEOIL", **changes)


def test_evening_mcx_trade_and_daily_limit_after_the_nse_close(workspace):
    options, spot = mcx_market()
    mask = (options.strike == 6000) & (options.opt_type == "CE") & (options.ts >= pd.Timestamp(f"{SUMMER} 22:00"))
    options.loc[mask, ["open", "high", "low", "close"]] = 400.0
    write_bars(workspace, "CRUDEOIL", options, spot)
    strategy = crude(schedule=[{"start": "18:00", "end": "18:00", "every_min": 1}], exit={"intraday_at": "23:00"},
                     capital=100000.0, daily_limit={"max_loss_pct": 5.0})
    result = run_backtest(strategy, SUMMER, SUMMER, rates=ZERO)
    legs = result["legs"]
    assert set(legs.entry_ts) == {f"{SUMMER}T18:01"} and legs.qty.iloc[0] == 100
    assert set(legs.reason) == {"daily_limit"} and set(legs.exit_ts) == {f"{SUMMER}T22:01"}


def test_mcx_expiry_settles_at_session_close(workspace):
    write_bars(workspace, "CRUDEOIL", *mcx_market())
    result = run_backtest(crude(schedule=[{"start": "20:00", "end": "20:00", "every_min": 1}]), SUMMER, SUMMER, rates=ZERO)
    assert result["trades"].exit_reason.iloc[0] == "expiry" and result["trades"].exit_ts.iloc[0] == f"{SUMMER}T23:29"


def test_any_instrument_can_be_ticked_for_any_strategy(workspace):
    day = "2026-03-03"
    write_bars(workspace, "NIFTY", *flat_market())
    options, spot = mcx_market(day)
    write_bars(workspace, "CRUDEOIL", options, spot)
    result = run_backtest(base_strategy(), day, day, symbols=["NIFTY", "CRUDEOIL"], rates=ZERO)
    assert set(result["trades"].symbol) == {"NIFTY", "CRUDEOIL"}
    with pytest.raises(SpecError, match="not configured"):
        run_backtest(base_strategy(), day, day, symbols=["COPPER"], rates=ZERO)


def test_signal_before_an_instrument_opens_is_skipped_not_moved(workspace):
    write_bars(workspace, "NIFTY", *flat_market())
    strategy = base_strategy(schedule=[{"start": "09:05", "end": "09:05", "every_min": 1}, {"start": "09:20", "end": "09:20", "every_min": 1}])
    result = run_backtest(strategy, "2026-03-03", "2026-03-03", rates=ZERO)
    assert result["trades"].signal_ts.tolist() == ["2026-03-03T09:20"]
    assert result["skips"].reason.tolist() == ["outside_session"]


def test_evening_times_are_valid_and_early_times_are_not():
    assert parse_strategy(crude(schedule=[{"start": "23:30", "end": "23:30", "every_min": 1}]))
    with pytest.raises(SpecError, match="outside market hours"):
        parse_strategy(crude(schedule=[{"start": "08:59", "end": "09:30", "every_min": 1}]))


def test_upstox_mcx_contracts_come_from_the_instrument_file(workspace):
    def ms(day):
        return int(datetime.fromisoformat(f"{day}T23:30:00+05:30").timestamp() * 1000)

    rows = [
        {"instrument_type": "CE", "underlying_symbol": "CRUDEOIL", "expiry": ms("2026-07-16"), "strike_price": 6000.0, "instrument_key": "MCX_FO|1"},
        {"instrument_type": "PE", "underlying_symbol": "CRUDEOIL", "expiry": ms("2026-07-16"), "strike_price": 6000.0, "instrument_key": "MCX_FO|2"},
        {"instrument_type": "FUT", "underlying_symbol": "CRUDEOIL", "expiry": ms("2026-07-20"), "instrument_key": "MCX_FO|9"},
        {"instrument_type": "FUT", "underlying_symbol": "CRUDEOIL", "expiry": ms("2026-06-19"), "instrument_key": "MCX_FO|8"},
        {"instrument_type": "CE", "underlying_symbol": "GOLD", "expiry": ms("2026-07-24"), "strike_price": 98000.0, "instrument_key": "MCX_FO|5"},
    ]

    def handler(request):
        assert request.url.host == "assets.upstox.com" and "authorization" not in request.headers
        return httpx.Response(200, content=gzip.compress(json.dumps(rows).encode()))

    broker = UpstoxBroker({"access_token": "x"}, transport=httpx.MockTransport(handler))
    assert broker.expiries("CRUDEOIL") == ["2026-07-16"]
    listing = broker.instruments("CRUDEOIL", "2026-07-16")
    assert listing.spot_key == "MCX_FO|9" and listing.contracts == {(6000.0, "CE"): "MCX_FO|1", (6000.0, "PE"): "MCX_FO|2"}
    assert broker.expiries("GOLD") == ["2026-07-24"]


def test_angel_mcx_uses_the_future_as_underlying(workspace):
    master = [
        {"token": "11", "symbol": "CRUDEOIL16JUL266000CE", "name": "CRUDEOIL", "expiry": "16JUL2026", "strike": "600000.000000", "instrumenttype": "OPTFUT", "exch_seg": "MCX"},
        {"token": "12", "symbol": "CRUDEOIL16JUL266000PE", "name": "CRUDEOIL", "expiry": "16JUL2026", "strike": "600000.000000", "instrumenttype": "OPTFUT", "exch_seg": "MCX"},
        {"token": "90", "symbol": "CRUDEOIL20JUL26FUT", "name": "CRUDEOIL", "expiry": "20JUL2026", "strike": "-1", "instrumenttype": "FUTCOM", "exch_seg": "MCX"},
    ]

    def handler(request):
        if request.url.path.endswith("OpenAPIScripMaster.json"):
            return httpx.Response(200, json=master)
        if request.url.path.endswith("loginByPassword"):
            return httpx.Response(200, json={"status": True, "data": {"jwtToken": "tok", "feedToken": "feed"}})
        tokens = json.loads(request.content)["exchangeTokens"]["MCX"]
        prices = {"90": 6010.0, "11": 95.0, "12": 85.0}
        return httpx.Response(200, json={"status": True, "data": {"fetched": [{"symbolToken": t, "ltp": prices[t]} for t in tokens]}})

    broker = AngelOneBroker({"api_key": "k", "client_id": "A1", "pin": "1", "totp_secret": "JBSWY3DPEHPK3PXP"}, transport=httpx.MockTransport(handler))
    assert broker.expiries("CRUDEOIL") == ["2026-07-16"]
    chain = broker.chain("CRUDEOIL", "2026-07-16")
    assert chain.spot == 6010.0 and chain.strikes.tolist() == [6000.0] and chain.ce[0] == 95.0
    listing = broker.instruments("CRUDEOIL", "2026-07-16")
    assert listing.spot_key == "5|90" and listing.contracts[(6000.0, "PE")] == "5|12"


class McxBroker(Broker):
    label = "Fake"

    def expiries(self, symbol):
        return [SUMMER]

    def instruments(self, symbol, expiry):
        return Instruments(symbol, expiry, "FUT", {(float(k), t): f"{k}{t}" for k in (5900, 6000, 6100) for t in ("CE", "PE")})


def test_paper_trades_mcx_in_the_evening():
    session = paper.PaperSession(crude(schedule=[{"start": "21:00", "end": "21:00", "every_min": 1}], exit={"intraday_at": "23:00"}), ["CRUDEOIL"], {"options": {"buy": 0.07213, "sell": 0.19213}})
    session.prepare_day(datetime.fromisoformat(f"{SUMMER}T20:58:00"), McxBroker())

    def tick(hhmm, second, **override):
        moment = datetime.fromisoformat(f"{SUMMER}T{hhmm}:{second:02d}")
        session.on_tick(moment, "FUT", 6000.0)
        for strike in (5900, 6000, 6100):
            for kind in ("CE", "PE"):
                intrinsic = max(6000 - strike, 0) if kind == "CE" else max(strike - 6000, 0)
                session.on_tick(moment, f"{strike}{kind}", override.get(f"{strike}{kind}", 80.0 + intrinsic))

    tick("21:00", 10)
    tick("21:01", 2)
    assert len(session.state["open"]) == 1 and session.state["open"][0]["legs"][0]["qty"] == 100
    tick("22:59", 30)
    tick("23:00", 1)
    assert session.state["closed"][0]["exit_reason"] == "time"

"""Leg builder: the Upstox instrument file, lot quantities, bid and ask execution, exits and the API."""
from __future__ import annotations

import gzip
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app import instrument_file, legs, paper
from app.strategy_spec import SpecError
from test_live_paper import DAY, RATES, FakeBroker, at

IST = timezone(timedelta(hours=5, minutes=30))
LATER = "2026-12-29"
RATES_ALL = {"options": {"buy": 0.07213, "sell": 0.19213}, "futures": {"buy": 0.004525, "sell": 0.054685}, "equity_delivery": {"buy": 0.1188, "sell": 0.1038}}


def ms(day: str, hhmm: str = "15:30") -> int:
    return int(datetime.fromisoformat(f"{day}T{hhmm}:00").replace(tzinfo=IST).timestamp() * 1000)


def option(strike, kind, expiry=LATER, token=None):
    return {"segment": "NSE_FO", "name": "NIFTY", "exchange": "NSE", "expiry": ms(expiry), "instrument_type": kind, "underlying_symbol": "NIFTY",
            "instrument_key": f"NSE_FO|{token or int(strike) + (1 if kind == 'CE' else 2)}", "exchange_token": str(token or int(strike)), "lot_size": 65,
            "qty_multiplier": 1.0, "underlying_key": "NSE_INDEX|Nifty 50", "underlying_type": "INDEX", "trading_symbol": f"NIFTY {strike} {kind} 29 DEC 26",
            "strike_price": float(strike)}


ROWS = [option(k, t) for k in (24900, 25000, 25100) for t in ("CE", "PE")] + [
    {"segment": "MCX_FO", "name": "NATURALGAS", "exchange": "MCX", "expiry": ms("2026-12-23", "23:30"), "instrument_type": "CE", "underlying_symbol": "NATURALGAS",
     "instrument_key": "MCX_FO|583835", "exchange_token": "583835", "lot_size": 1250, "qty_multiplier": 1250.0, "underlying_key": "MCX_FO|583000",
     "underlying_type": "COM", "trading_symbol": "NATURALGAS 315 CE 23 DEC 26", "strike_price": 315.0},
    {"segment": "MCX_FO", "name": "GOLD", "exchange": "MCX", "expiry": ms("2027-02-05", "23:30"), "instrument_type": "FUT", "underlying_symbol": "GOLD",
     "instrument_key": "MCX_FO|440001", "exchange_token": "440001", "lot_size": 1, "qty_multiplier": 100.0, "underlying_key": "MCX_COM|1",
     "underlying_type": "COM", "trading_symbol": "GOLD FUT 05 FEB 27", "strike_price": 0.0},
    {"segment": "MCX_FO", "name": "GOLDM", "exchange": "MCX", "expiry": ms("2027-02-05", "23:30"), "instrument_type": "FUT", "underlying_symbol": "GOLDM",
     "instrument_key": "MCX_FO|440002", "exchange_token": "440002", "lot_size": 100, "qty_multiplier": 10.0, "underlying_key": "MCX_COM|2",
     "underlying_type": "COM", "trading_symbol": "GOLDM FUT 05 FEB 27", "strike_price": 0.0},
    {"segment": "NSE_COM", "name": "NATURALGAS", "exchange": "NSE", "expiry": ms("2026-12-21", "23:30"), "instrument_type": "CE", "underlying_symbol": "NATURALGAS",
     "instrument_key": "NSE_COM|127536", "exchange_token": "127536", "lot_size": 1, "qty_multiplier": 1250.0, "underlying_key": "NSE_COM|130070",
     "underlying_type": "COM", "trading_symbol": "NATURALGAS 380 CE 21 DEC 26", "strike_price": 380.0},
    {"segment": "NSE_EQ", "name": "RELIANCE INDUSTRIES LTD", "exchange": "NSE", "instrument_type": "EQ", "instrument_key": "NSE_EQ|INE002A01018",
     "exchange_token": "2885", "lot_size": 1, "trading_symbol": "RELIANCE"},
    {"segment": "NSE_EQ", "name": "GOI LOAN", "exchange": "NSE", "instrument_type": "GS", "instrument_key": "NSE_EQ|IN0020", "lot_size": 1, "trading_symbol": "736GS2052"},
    {"segment": "NSE_INDEX", "name": "Nifty 50", "exchange": "NSE", "instrument_type": "INDEX", "instrument_key": "NSE_INDEX|Nifty 50", "trading_symbol": "NIFTY"},
]


@pytest.fixture()
def instrument_store(workspace):
    body = gzip.compress(json.dumps(ROWS).encode())
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body) if request.url == httpx.URL(instrument_file.URL) else httpx.Response(404))
    return instrument_file.refresh(transport=transport)


def test_lot_quantity_follows_each_segment():
    frame = instrument_file.condense(ROWS).set_index("key")
    assert frame.loc["NSE_FO|25001", "units_per_lot"] == 65
    assert frame.loc["MCX_FO|583835", "units_per_lot"] == 1250, "1 lot of MCX natural gas is 1250 mmBtu, not 1"
    assert frame.loc["MCX_FO|440001", "units_per_lot"] == 100, "MCX gold: lot_size says 1 but a lot is 100 x the quoted price"
    assert frame.loc["MCX_FO|440002", "units_per_lot"] == 10, "MCX gold mini: lot_size says 100 but the multiplier is 10"
    assert frame.loc["NSE_COM|127536", "units_per_lot"] == 1250
    assert frame.loc["NSE_EQ|INE002A01018", "type"] == "EQ" and frame.loc["NSE_EQ|INE002A01018", "units_per_lot"] == 1
    assert "NSE_EQ|IN0020" not in frame.index and "NSE_INDEX|Nifty 50" not in frame.index


def test_refresh_status_symbols_and_contracts(instrument_store):
    assert instrument_store["ready"] and instrument_store["rows"] == 11
    assert [s["id"] for s in instrument_store["segments"]] == ["NSE_FO", "MCX_FO", "NSE_EQ", "NSE_COM"]
    nse = instrument_file.symbols("NSE_FO")
    assert nse == [{"symbol": "NIFTY", "index": True, "types": ["CE", "PE"], "units_per_lot": 65.0}]
    assert [s["symbol"] for s in instrument_file.symbols("MCX_FO")] == ["GOLD", "GOLDM", "NATURALGAS"]
    chain = instrument_file.contracts("NSE_FO", "nifty", "CE")
    assert chain["expiries"] == [LATER] and chain["expiry"] == LATER and chain["underlying_key"] == "NSE_INDEX|Nifty 50"
    assert [r["strike"] for r in chain["rows"]] == [24900, 25000, 25100] and chain["rows"][1]["token"] == "25000"
    assert instrument_file.contracts("NSE_EQ", "RELIANCE")["rows"][0]["key"] == "NSE_EQ|INE002A01018"
    with pytest.raises(instrument_file.InstrumentFileError):
        instrument_file.contracts("NSE_FO", "NIFTY", "FUT")
    found = instrument_file.search("nifty 25000 ce")
    assert found["total"] == 1 and found["results"][0]["key"] == "NSE_FO|25001"


def test_refresh_failure_keeps_the_saved_file(instrument_store):
    broken = httpx.MockTransport(lambda request: httpx.Response(500))
    with pytest.raises(instrument_file.InstrumentFileError):
        instrument_file.refresh(transport=broken)
    assert instrument_file.status()["rows"] == 11


def plan_for(picks, **options):
    found = {r["key"]: r for r in instrument_file.condense(ROWS).to_dict("records")}
    return legs.build_plan("", picks, found, today=DAY, **options)


def test_plan_checks():
    plan = plan_for([{"key": "NSE_FO|25001", "action": "SELL", "lots": 2}, {"key": "MCX_FO|583835", "action": "BUY", "lots": 1}])
    assert plan["underlyings"] == ["NATURALGAS", "NIFTY"] and plan["name"].startswith("S NIFTY 25000 CE")
    session = legs.LegSession(plan, RATES_ALL)
    assert [l["qty"] for l in session.state["pending"][0]["legs"]] == [130, 1250]
    with pytest.raises(SpecError, match="at most 8"):
        plan_for([{"key": "NSE_FO|25001", "action": "BUY", "lots": 1}] * 9)
    with pytest.raises(SpecError, match="whole number"):
        plan_for([{"key": "NSE_FO|25001", "action": "BUY", "lots": 1.5}])
    with pytest.raises(SpecError, match="not in the instrument file"):
        plan_for([{"key": "NSE_FO|1", "action": "BUY", "lots": 1}])
    with pytest.raises(SpecError, match="action"):
        plan_for([{"key": "NSE_FO|25001", "action": "HOLD", "lots": 1}])


def test_execution_at_bid_and_ask_then_stop_loss():
    plan = plan_for([{"key": "NSE_FO|25001", "action": "SELL", "lots": 1}, {"key": "NSE_FO|25002", "action": "SELL", "lots": 1}], stop_loss=2000)
    session = legs.LegSession(plan, RATES_ALL)
    session.prepare_day(at("09:30", 0))
    session.fill_from_quotes(at("09:30", 0), {"NSE_FO|25001": {"bid": 99.5, "ask": 100.5, "ltp": 100.0}, "NSE_FO|25002": {"bid": 89.5, "ask": 90.5, "ltp": 90.0}})
    position = session.state["open"][0]
    assert [l["entry"] for l in position["legs"]] == [99.5, 89.5], "a sell executes at the best bid"
    assert all(l["filled_at"] == "bid" for l in position["legs"])
    session.on_tick(at("09:31", 5), "NSE_FO|25001", 110.0)
    assert session.state["open"], "loss of (110 - 99.5) x 65 = 682.5 is inside the 2000 stop"
    session.on_tick(at("09:32", 5), "NSE_FO|25001", 131.0)
    assert not session.state["open"] and session.finished
    closed = session.state["closed"][0]
    assert closed["exit_reason"] == "stop" and closed["gross_pnl"] == pytest.approx(-(131.0 - 99.5) * 65 - (90.0 - 89.5) * 65)


def test_closed_market_waits_for_first_tick_and_buy_pays_ask():
    plan = plan_for([{"key": "MCX_FO|583835", "action": "BUY", "lots": 2}], target=5000)
    session = legs.LegSession(plan, RATES_ALL)
    early = datetime.fromisoformat(f"{DAY}T08:30:00")
    session.fill_from_quotes(early, {"MCX_FO|583835": {"bid": 10.0, "ask": 10.2, "ltp": 10.1}})
    assert session.state["pending"] and not session.state["open"], "before 09:00 the MCX quote is not executable"
    session.on_tick(at("09:05", 0), "MCX_FO|583835", 10.3)
    assert session.state["open"][0]["legs"][0]["entry"] == 10.3
    session.on_tick(at("09:10", 0), "MCX_FO|583835", 12.3)
    assert session.state["closed"][0]["exit_reason"] == "target" and session.state["closed"][0]["gross_pnl"] == pytest.approx(2.0 * 2500)
    session2 = legs.LegSession(plan, RATES_ALL)
    session2.fill_from_quotes(at("09:30", 0), {"MCX_FO|583835": {"bid": 10.0, "ask": 10.2, "ltp": 10.1}})
    assert session2.state["open"][0]["legs"][0]["entry"] == 10.2, "a buy executes at the best ask"


def test_exit_time_and_expiry_settlement():
    plan = plan_for([{"key": "NSE_FO|25001", "action": "BUY", "lots": 1}], exit_time="15:00")
    session = legs.LegSession(plan, RATES_ALL)
    session.fill_from_quotes(at("09:30", 0), {"NSE_FO|25001": {"bid": 99.0, "ask": 101.0, "ltp": 100.0}})
    session.advance(at("14:59", 0))
    assert session.state["open"]
    session.advance(at("15:00", 1))
    assert session.state["closed"][0]["exit_reason"] == "time"

    plan = plan_for([{"key": "NSE_FO|25001", "action": "SELL", "lots": 1}])
    session = legs.LegSession(plan, RATES_ALL)
    session.fill_from_quotes(at("09:30", 0), {"NSE_FO|25001": {"bid": 99.0, "ask": 101.0, "ltp": 100.0}})
    session.on_tick(at("15:20", 0), "NSE_INDEX|Nifty 50", 25040.0)
    session.advance(datetime.fromisoformat(f"{LATER}T15:41:00"))
    leg = session.state["closed"][0]["legs"][0]
    assert leg["reason"] == "expiry" and leg["exit"] == pytest.approx(40.0) and leg["exit_cost"] == 0.0


def test_leg_margin_uses_segment_rates():
    plan = plan_for([{"key": "NSE_FO|25001", "action": "SELL", "lots": 1}, {"key": "NSE_FO|25101", "action": "BUY", "lots": 1}], capital=100000)
    session = legs.LegSession(plan, RATES_ALL)
    session.fill_from_quotes(at("09:30", 0), {"NSE_FO|25001": {"bid": 100.0, "ask": 101.0}, "NSE_FO|25101": {"bid": 60.0, "ask": 61.0}})
    session.state["spot"]["NIFTY"] = 25000.0
    margin = legs.margin_status(plan, session.state)
    # bear call spread: max loss (100 - 39 credit) x 65 plus 2% exposure on the sold leg
    assert margin["margin_used"] == pytest.approx(61 * 65 + 0.02 * 25000 * 65)
    assert margin["margin_utilisation"] == pytest.approx(round(100 * margin["margin_used"] / 100000, 2))


class QuoteBroker(FakeBroker):
    def quotes(self, keys):
        return {k: {"bid": 99.0, "ask": 101.0, "ltp": 100.0} for k in keys}


@pytest.fixture()
def client(workspace, monkeypatch, instrument_store):
    import app.main as main
    monkeypatch.setattr(paper, "SAVE_SECONDS", 0.0)
    broker, clock = QuoteBroker(), {"now": at("09:30", 0)}
    manager = paper.ForwardManager(broker_factory=lambda name: broker, clock=lambda: clock["now"])
    monkeypatch.setattr(main, "manager", manager)
    monkeypatch.setattr(main.secure_store, "describe", lambda name: {"id": name, "configured": name == "upstox"})
    with TestClient(main.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as test_client:
        yield test_client, manager, broker, clock


def test_leg_trade_api(client):
    http, manager, broker, clock = client
    assert http.get("/api/instruments").json()["rows"] == 11
    assert http.get("/api/instruments/symbols", params={"segment": "MCX_FO"}).json()[2]["units_per_lot"] == 1250
    assert http.post("/api/quotes", json={"keys": ["NSE_FO|25001"]}).json()["quotes"]["NSE_FO|25001"]["ask"] == 101.0
    body = {"legs": [{"key": "NSE_FO|25001", "action": "SELL", "lots": 1}, {"key": "NSE_FO|24902", "action": "BUY", "lots": 1}], "name": "My spread", "capital": 200000}
    response = http.post("/api/forward/legs", json=body)
    assert response.status_code == 200, response.text
    session_id = response.json()["id"]
    shown = http.get(f"/api/forward/{session_id}").json()
    assert shown["strategy"] == "My spread" and shown["kind"] == "legs" and shown["manual"] and shown["open_positions"] == 1
    assert {l["label"]: l["entry"] for l in shown["open"][0]["legs"]} == {"NIFTY 25000 CE 29 DEC 26": 99.0, "NIFTY 24900 PE 29 DEC 26": 101.0}
    assert shown["margin_allocated"] == 200000 and shown["margin_used"] > 0
    manager.pump()
    assert "NSE_FO|25001" in broker.feed.keys and "NSE_INDEX|Nifty 50" in broker.feed.keys
    clock["now"] = at("09:31", 5)
    broker.feed.on_ticks([("NSE_FO|25001", 105.0)])
    manager.pump()
    live = manager.live_snapshot(session_id)
    assert any(v[0] == 105.0 for v in live["legs"].values())
    report = http.get(f"/api/forward/{session_id}/report.xlsx")
    assert report.status_code == 200
    assert http.post(f"/api/forward/{session_id}/stop").json() == {"stopped": True}
    assert http.get(f"/api/forward/{session_id}").json()["closed"][0]["exit_reason"] == "session_stopped"
    too_many = http.post("/api/forward/legs", json={"legs": [{"key": "NSE_FO|25001", "action": "BUY", "lots": 1}] * 9})
    assert too_many.status_code == 422


def test_leg_trade_ends_when_all_legs_exit(client):
    http, manager, broker, clock = client
    session_id = http.post("/api/forward/legs", json={"legs": [{"key": "NSE_FO|25001", "action": "BUY", "lots": 1}], "target": 500}).json()["id"]
    manager.pump()
    clock["now"] = at("09:31", 5)
    broker.feed.on_ticks([("NSE_FO|25001", 120.0)])
    manager.pump()
    shown = http.get(f"/api/forward/{session_id}").json()
    assert shown["status"] == "stopped" and shown["closed"][0]["exit_reason"] == "target"


def test_quotes_need_upstox(client, monkeypatch):
    import app.main as main
    http = client[0]
    monkeypatch.setattr(main.secure_store, "describe", lambda name: {"id": name, "configured": False})
    assert http.post("/api/quotes", json={"keys": ["NSE_FO|25001"]}).status_code == 409


def test_upstox_quote_parsing():
    from app.brokers.upstox import UpstoxBroker
    payload = {"status": "success", "data": {"NSE_FO:NIFTY25000CE": {"instrument_token": "NSE_FO|25001", "last_price": 100.0, "net_change": 1.5, "oi": 10,
                                                                     "depth": {"buy": [{"price": 99.5, "quantity": 650}], "sell": [{"price": 0, "quantity": 0}, {"price": 100.5, "quantity": 130}]}},
                                             "NSE_INDEX:Nifty 50": {"instrument_token": "NSE_INDEX|Nifty 50", "last_price": 25010.0, "depth": {}}}}
    seen = {}

    def handler(request):
        seen["path"], seen["keys"] = request.url.path, request.url.params["instrument_key"]
        return httpx.Response(200, json=payload)

    broker = UpstoxBroker({"access_token": "test-token"}, transport=httpx.MockTransport(handler))
    quotes = broker.quotes(["NSE_FO|25001", "NSE_INDEX|Nifty 50"])
    assert seen["path"].endswith("/market-quote/quotes") and seen["keys"] == "NSE_FO|25001,NSE_INDEX|Nifty 50"
    assert quotes["NSE_FO|25001"]["bid"] == 99.5 and quotes["NSE_FO|25001"]["ask"] == 100.5 and quotes["NSE_FO|25001"]["ltp"] == 100.0
    assert quotes["NSE_INDEX|Nifty 50"] == {"ltp": 25010.0, "bid": None, "ask": None, "bid_qty": None, "ask_qty": None, "change": None, "oi": None}


# Live bid and ask on the forward test page
class DepthBroker(FakeBroker):
    calls = 0

    def quotes(self, keys):
        DepthBroker.calls += 1
        return {k: {"bid": 95.0 + i, "ask": 96.0 + i, "ltp": 95.5 + i} for i, k in enumerate(sorted(keys))}


def strategy_session(monkeypatch, broker):
    import app.main as main
    from conftest import base_strategy
    from test_live_paper import STRIKES, quote
    monkeypatch.setattr(paper, "SAVE_SECONDS", 0.0)
    clock = {"now": at("09:19", 0)}
    manager = paper.ForwardManager(broker_factory=lambda name: broker, clock=lambda: clock["now"])
    monkeypatch.setattr(main, "manager", manager)
    session_id = manager.create("x", "upstox", base_strategy(name="delta 0dte"), ["NIFTY"], RATES)
    manager.pump()
    for minute, second in (("09:20", 10), ("09:21", 1)):
        clock["now"] = at(minute, second)
        broker.feed.on_ticks([("SPOT", 25000.0)] + [(f"{DAY}|{k:g}{t}", quote(k, t)) for k in STRIKES for t in ("CE", "PE")])
        manager.pump()
    return manager, session_id


def test_strategy_legs_get_live_bid_and_ask(workspace, monkeypatch):
    import app.main as main
    DepthBroker.calls = 0
    with TestClient(main.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as http:
        manager, session_id = strategy_session(monkeypatch, DepthBroker())
        position = manager.live_snapshot(session_id)
        depth = manager.live_quotes(session_id)
        assert set(depth["depth"]) == set(position["legs"]) and depth["depth_error"] == ""
        assert all(bid < ask for bid, ask in depth["depth"].values())
        calls = DepthBroker.calls
        manager.live_quotes(session_id)
        assert DepthBroker.calls == calls, "quotes are cached for 1.5 seconds so the broker is not asked on every push"
        with http.websocket_connect(f"ws://localhost/api/forward/{session_id}/live") as socket:
            first = socket.receive_json()
            assert first["depth"] == depth["depth"] and set(first["legs"]) == set(first["depth"])


def test_broker_without_bid_and_ask_reports_why(workspace, monkeypatch):
    manager, session_id = strategy_session(monkeypatch, FakeBroker())
    depth = manager.live_quotes(session_id)
    assert all(v == [None, None] for v in depth["depth"].values()) and "does not provide bid and ask" in depth["depth_error"]
    assert manager.live_quotes(999) == {"depth": {}, "depth_error": ""}


def test_leg_trade_bid_and_ask_by_instrument_key(client):
    http, manager, broker, clock = client
    session_id = http.post("/api/forward/legs", json={"legs": [{"key": "NSE_FO|25001", "action": "SELL", "lots": 1}]}).json()["id"]
    manager.pump()
    assert manager.live_quotes(session_id)["depth"] == {"1-0": [99.0, 101.0]}


def test_angel_one_full_quote_parsing():
    from app.brokers.angelone import AngelOneBroker
    seen = []

    def handler(request):
        if request.url.path.endswith("loginByPassword"):
            return httpx.Response(200, json={"status": True, "data": {"jwtToken": "jwt", "feedToken": "feed"}})
        payload = json.loads(request.content)
        seen.append(payload)
        rows = [{"symbolToken": token, "ltp": 101.5, "netChange": 2.0, "opnInterest": 5,
                 "depth": {"buy": [{"price": 101.0, "quantity": 75}], "sell": [{"price": 0.0, "quantity": 0}, {"price": 102.0, "quantity": 150}]}}
                for tokens in payload["exchangeTokens"].values() for token in tokens]
        return httpx.Response(200, json={"status": True, "data": {"fetched": rows}})

    broker = AngelOneBroker({"api_key": "k", "client_id": "c", "pin": "1", "totp_secret": "JBSWY3DPEHPK3PXP"}, transport=httpx.MockTransport(handler))
    quotes = broker.quotes(["2|43210", "5|99999", "bad"])
    assert {p["mode"] for p in seen} == {"FULL"} and {e for p in seen for e in p["exchangeTokens"]} == {"NFO", "MCX"}
    assert quotes["2|43210"]["bid"] == 101.0 and quotes["2|43210"]["ask"] == 102.0 and quotes["5|99999"]["ltp"] == 101.5
    assert "bad" not in quotes


# Angel One instrument file, file replacement, and quotes streamed from the feed
ANGEL_ROWS = [
    {"token": "99926000", "symbol": "Nifty 50", "name": "NIFTY", "expiry": "", "strike": "0.000000", "lotsize": "1", "instrumenttype": "AMXIDX", "exch_seg": "NSE", "tick_size": "0.000000"},
    {"token": "35235", "symbol": "NIFTY29DEC2625000CE", "name": "NIFTY", "expiry": "29DEC2026", "strike": "2500000.000000", "lotsize": "65", "instrumenttype": "OPTIDX", "exch_seg": "NFO", "tick_size": "5.000000"},
    {"token": "35236", "symbol": "NIFTY29DEC2625000PE", "name": "NIFTY", "expiry": "29DEC2026", "strike": "2500000.000000", "lotsize": "65", "instrumenttype": "OPTIDX", "exch_seg": "NFO", "tick_size": "5.000000"},
    {"token": "2885", "symbol": "RELIANCE-EQ", "name": "RELIANCE", "expiry": "", "strike": "-1.000000", "lotsize": "1", "instrumenttype": "", "exch_seg": "NSE", "tick_size": "10.000000"},
    {"token": "2886", "symbol": "RELIANCE-GB", "name": "RELIANCE", "expiry": "", "strike": "-1.000000", "lotsize": "1", "instrumenttype": "", "exch_seg": "NSE", "tick_size": "1.000000"},
    {"token": "125965", "symbol": "RELIANCE29DEC261300CE", "name": "RELIANCE", "expiry": "29DEC2026", "strike": "130000.000000", "lotsize": "500", "instrumenttype": "OPTSTK", "exch_seg": "NFO", "tick_size": "5.000000"},
    {"token": "556638", "symbol": "GOLD27DEC26159000CE", "name": "GOLD", "expiry": "27DEC2026", "strike": "15900000.000000", "lotsize": "1", "instrumenttype": "OPTFUT", "exch_seg": "MCX", "tick_size": "50.000000"},
    {"token": "440001", "symbol": "GOLD05FEB27FUT", "name": "GOLD", "expiry": "05FEB2027", "strike": "0.000000", "lotsize": "1", "instrumenttype": "FUTCOM", "exch_seg": "MCX", "tick_size": "100.000000"},
    {"token": "583857", "symbol": "NATURALGAS23DEC26315CE", "name": "NATURALGAS", "expiry": "23DEC2026", "strike": "31500.000000", "lotsize": "1250", "instrumenttype": "OPTFUT", "exch_seg": "MCX", "tick_size": "10.000000"},
    {"token": "10332", "symbol": "USDINR26D2992.875CE", "name": "USDINR", "expiry": "29DEC2026", "strike": "928750000.000000", "lotsize": "1", "instrumenttype": "OPTCUR", "exch_seg": "CDS", "tick_size": "25000.000000"},
    {"token": "9", "symbol": "IGNORED", "name": "X", "expiry": "29DEC2026", "strike": "1", "lotsize": "1", "instrumenttype": "OPTFUT", "exch_seg": "NCO", "tick_size": "1"},
]


def test_angel_rows_match_the_upstox_columns():
    frame = instrument_file.condense_angel(ANGEL_ROWS).set_index("key")
    ce = frame.loc["2|35235"]
    assert (ce["segment"], ce["type"], ce["strike"], ce["expiry"], ce["units_per_lot"]) == ("NSE_FO", "CE", 25000.0, "2026-12-29", 65)
    assert ce["underlying_key"] == "1|99926000" and ce["underlying_type"] == "INDEX" and ce["symbol"] == "NIFTY 25000 CE 29 DEC 26"
    assert frame.loc["2|125965", "underlying_key"] == "1|2885" and frame.loc["2|125965", "strike"] == 1300.0
    gold = frame.loc["5|556638"]
    assert gold["units_per_lot"] == 100, "Angel One lists gold with lot size 1; a lot is 100 x the quoted price"
    assert gold["underlying_key"] == "5|440001" and gold["strike"] == 159000.0
    assert frame.loc["5|583857", "units_per_lot"] == 1250
    assert frame.loc["13|10332", "strike"] == pytest.approx(92.875) and frame.loc["13|10332", "units_per_lot"] == 1000
    assert frame.loc["1|2885", "type"] == "EQ" and frame.loc["1|2885", "symbol"] == "RELIANCE"
    assert "1|2886" not in frame.index and "1|99926000" not in frame.index and not any(k.startswith("7|") for k in frame.index)


def test_refresh_replaces_and_deletes_the_previous_file(workspace, monkeypatch):
    from app.config import cache_dir
    legacy = cache_dir() / "upstox_instruments.parquet"
    legacy.write_bytes(b"old")
    body = gzip.compress(json.dumps(ROWS).encode())
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body))
    first = instrument_file.refresh("upstox", transport=transport)
    stamps = iter([datetime(2026, 11, 20, 9, 0, 0), datetime(2026, 11, 20, 9, 5, 0), datetime(2026, 11, 20, 9, 10, 0)])

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(stamps)

    monkeypatch.setattr(instrument_file, "datetime", Clock)
    second = instrument_file.refresh("upstox", transport=transport)
    third = instrument_file.refresh("upstox", transport=transport)
    files = sorted(p.name for p in cache_dir().glob("instruments_upstox_*.parquet"))
    assert files == [third["file"]] and third["removed_files"] == 1 and not legacy.exists()
    assert first["removed_files"] >= 1 and second["file"] != third["file"]
    angel = httpx.MockTransport(lambda request: httpx.Response(200, json=ANGEL_ROWS))
    assert instrument_file.refresh("angelone", transport=angel)["rows"] == 8
    assert [p.name for p in cache_dir().glob("instruments_upstox_*.parquet")] == [third["file"]], "each broker keeps its own file"
    assert instrument_file.contracts("NSE_FO", "NIFTY", "CE", broker="angelone")["rows"][0]["key"] == "2|35235"


def test_feed_ticks_carry_bid_and_ask_to_quotes_and_pages(client):
    http, manager, broker, clock = client
    quotes = manager.watch("upstox", ["NSE_FO|25001"])
    assert quotes["NSE_FO|25001"] == {"ltp": 100.0, "bid": 99.0, "ask": 101.0}, "a closed market starts from one quote snapshot"
    version = manager.wait_change(-1, 0)
    broker.feed.on_ticks([("NSE_FO|25001", 102.5, 102.0, 103.0)])
    assert manager.wait_change(version, 1.0) != version, "a tick wakes waiting pages at once"
    assert manager.quotes_for("upstox", ["NSE_FO|25001"])["NSE_FO|25001"] == {"ltp": 102.5, "bid": 102.0, "ask": 103.0}
    with http.websocket_connect("ws://localhost/api/quotes/live") as socket:
        socket.send_json({"broker": "upstox", "keys": ["NSE_FO|25001", "NSE_INDEX|Nifty 50"]})
        first = socket.receive_json()
        assert first["quotes"]["NSE_FO|25001"] == {"ltp": 102.5, "bid": 102.0, "ask": 103.0}
        broker.feed.on_ticks([("NSE_FO|25001", 104.0, 103.5, 104.5)])
        pushed = socket.receive_json()
        assert pushed["quotes"]["NSE_FO|25001"] == {"ltp": 104.0, "bid": 103.5, "ask": 104.5}


def test_quote_stream_refuses_a_broker_without_settings(client, monkeypatch):
    import app.main as main
    http = client[0]
    with http.websocket_connect("ws://localhost/api/quotes/live") as socket:
        socket.send_json({"broker": "angelone", "keys": ["2|35235"]})
        assert "Angel One settings" in socket.receive_json()["error"]


def test_execution_uses_the_streamed_order_book(client):
    http, manager, broker, clock = client
    manager.watch("upstox", ["NSE_FO|25001"])
    broker.feed.on_ticks([("NSE_FO|25001", 110.0, 109.5, 110.5)])
    calls = []
    original = broker.quotes
    broker.quotes = lambda keys: calls.append(keys) or original(keys)
    session_id = http.post("/api/forward/legs", json={"legs": [{"key": "NSE_FO|25001", "action": "BUY", "lots": 1}]}).json()["id"]
    leg = http.get(f"/api/forward/{session_id}").json()["open"][0]["legs"][0]
    assert leg["entry"] == 110.5 and leg["filled_at"] == "ask" and calls == []

"""Live tick paper trading: fills, stops, minute-close rules, feeds and outages."""
from __future__ import annotations

import json
import struct
from datetime import datetime, timedelta

import numpy as np
import pytest

from app import paper
from app.brokers import AuthError, Broker, BrokerError
from app.brokers.base import Instruments
from app.brokers.feeds import decode_angel, decode_upstox
from conftest import base_strategy

DAY = "2026-03-03"
RATES = {"options": {"buy": 0.07213, "sell": 0.19213}}
STRIKES = [24800.0, 24900.0, 25000.0, 25100.0, 25200.0]


def at(hhmm, second=30):
    return datetime.fromisoformat(f"{DAY}T{hhmm}:{second:02d}")


def quote(strike, kind):
    """Prices consistent with a forward of 25000, so ATM is the 25000 strike."""
    return 100.0 + max(25000.0 - strike if kind == "CE" else strike - 25000.0, 0.0)


class FakeBroker(Broker):
    label = "Fake"

    def __init__(self, expiries=(DAY,)):
        self.dates, self.fail, self.feed = list(expiries), None, None

    def test_connection(self):
        return "ok"

    def expiries(self, symbol):
        if self.fail:
            raise self.fail
        return self.dates

    def instruments(self, symbol, expiry):
        if self.fail:
            raise self.fail
        return Instruments(symbol, expiry, "SPOT", {(k, t): f"{expiry}|{k:g}{t}" for k in STRIKES for t in ("CE", "PE")})

    def tick_feed(self, on_ticks, on_status):
        class Feed:
            def __init__(self):
                self.keys, self.on_ticks = set(), on_ticks
                on_status("connected")

            def subscribe(self, keys):
                self.keys |= set(keys)

            def start(self):
                pass

            def stop(self):
                pass

        self.feed = Feed()
        return self.feed


class Runner:
    def __init__(self, **changes):
        self.broker = FakeBroker(changes.pop("dates", (DAY,)))
        self.session = paper.PaperSession(base_strategy(**changes), ["NIFTY"], RATES)
        self.session.prepare_day(at("09:18", 0), self.broker)
        self.prices = {f"{k:g}{t}": quote(k, t) for k in STRIKES for t in ("CE", "PE")}
        self.expiry = self.broker.dates[-1] if changes.get("expiry", {}).get("which") == "next_week" else DAY

    def market(self, moment, spot=25000.0, **quotes):
        self.prices.update(quotes)
        self.session.on_tick(moment, "SPOT", spot)
        for name, price in self.prices.items():
            self.session.on_tick(moment, f"{self.expiry}|{name}", price)

    def tick(self, moment, name, price):
        self.prices[name] = price
        self.session.on_tick(moment, f"{self.expiry}|{name}", price)

    def to(self, moment):
        self.session.advance(moment)

    def enter(self):
        self.market(at("09:20", 10))
        self.to(at("09:21", 0))
        assert len(self.session.state["pending"]) == 1
        self.market(at("09:21", 1))
        assert len(self.session.state["open"]) == 1
        return self.session.state["open"][0]


def test_signal_waits_for_minute_close_and_fills_on_next_minute_tick():
    run = Runner()
    run.market(at("09:20", 10))
    assert not run.session.state["pending"]
    run.to(at("09:21", 0))
    run.market(at("09:20", 59))
    assert not run.session.state["open"], "a tick before the fill minute must not fill"
    run.market(at("09:21", 2))
    assert run.session.state["open"][0]["legs"][0]["entry_ts"] == f"{DAY}T09:21:02"


def test_per_leg_stop_triggers_on_the_tick_that_reaches_it():
    run = Runner(stop={"mode": "per_leg", "multiplier": 2.0})
    position = run.enter()
    run.tick(at("10:00", 5), "25000CE", 199.0)
    assert "exit" not in position["legs"][0]
    run.tick(at("10:00", 6), "25000CE", 205.0)
    leg = position["legs"][0]
    assert (leg["reason"], leg["exit"], leg["exit_ts"]) == ("stop", 205.0, f"{DAY}T10:00:06")


def test_moved_stop_arms_at_minute_close_then_triggers_on_tick():
    run = Runner(stop={"mode": "per_leg", "multiplier": 2.0, "move_after_decay_pct": 30, "move_to_pct": 100})
    position = run.enter()
    run.tick(at("10:00", 10), "25000CE", 65.0)
    run.tick(at("10:00", 20), "25000CE", 101.0)
    assert "exit" not in position["legs"][0], "the stop has not moved until the minute closes on decayed price"
    run.tick(at("10:01", 50), "25000CE", 65.0)
    run.to(at("10:02", 0))
    assert position["legs"][0]["moved"] is True
    run.tick(at("10:02", 5), "25000CE", 100.0)
    assert position["legs"][0]["reason"] == "moved_stop"


def test_combined_stop_is_decided_at_close_and_fills_on_next_minute():
    run = Runner(stop={"mode": "combined", "multiplier": 1.5})
    position = run.enter()
    run.market(at("10:00", 30), **{"25000CE": 250.0})
    assert "exit" not in position["legs"][0]
    run.to(at("10:01", 0))
    run.tick(at("10:01", 3), "25000CE", 255.0)
    assert position["legs"][0]["reason"] == "stop" and position["legs"][0]["exit"] == 255.0


def test_time_exit_uses_first_tick_of_exit_minute():
    run = Runner(exit={"intraday_at": "12:00"})
    position = run.enter()
    run.market(at("11:59", 30))
    run.to(at("12:00", 0))
    run.tick(at("12:00", 2), "25000CE", 90.0)
    assert position["legs"][0]["reason"] == "time" and position["legs"][0]["exit"] == 90.0


def test_expiry_settles_at_intrinsic_with_no_exit_cost():
    run = Runner()
    run.enter()
    run.market(at("15:29", 40), spot=25040.0)
    run.to(at("15:30", 0))
    trade = run.session.state["closed"][0]
    assert trade["exit_reason"] == "expiry"
    assert trade["gross_pnl"] == pytest.approx((100 - 40 + 100) * 65)
    assert trade["costs"] == pytest.approx(2 * 100 * 65 * 0.0019213, abs=0.01)


def test_daily_limit_closes_all_and_blocks_new_entries():
    run = Runner(capital=100000.0, daily_limit={"max_loss_pct": 5.0}, schedule=[{"start": "09:20", "end": "09:20", "every_min": 1}, {"start": "10:30", "end": "10:30", "every_min": 1}])
    position = run.enter()
    run.market(at("10:00", 30), **{"25000CE": 300.0})
    run.to(at("10:01", 0))
    assert run.session.state["limit_hit"]
    run.market(at("10:01", 2))
    assert position["legs"][0]["reason"] == "daily_limit"
    run.market(at("10:30", 30))
    run.to(at("10:32", 0))
    run.market(at("10:32", 1))
    assert not run.session.state["open"] and not run.session.state["pending"]


def test_unfilled_entry_is_dropped_after_fill_wait():
    run = Runner()
    run.market(at("09:20", 10))
    run.to(at("09:21", 0))
    run.tick(at("09:21", 1), "25000CE", 100.0)
    run.to(at("09:27", 0))
    assert not run.session.state["pending"] and not run.session.state["open"]
    assert any("no tick to fill" in e["text"] for e in run.session.state["events"])


def test_next_week_entry_is_priced_from_its_own_expiry():
    run = Runner(dates=(DAY, "2026-03-10"), expiry={"which": "next_week"}, entry_days={"dte": []})
    assert run.enter()["expiry"] == "2026-03-10"


def test_session_survives_saving_and_reloading_state():
    run = Runner()
    run.enter()
    restored = paper.PaperSession(base_strategy(), ["NIFTY"], RATES, json.loads(json.dumps(run.session.state)))
    assert len(restored.state["open"]) == 1


def test_orb_future_is_rejected_for_live_paper():
    with pytest.raises(ValueError, match="ORB on options"):
        paper.PaperSession(base_strategy(orb={"instrument": "future"}, entry_days={"dte": []}), ["NIFTY"], RATES)


def varint(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def field(number, payload):
    return varint(number << 3 | 2) + varint(len(payload)) + payload


def upstox_frame(key, price, wrap):
    ltpc = varint(1 << 3 | 1) + struct.pack("<d", price) + varint(2 << 3) + varint(1740729552723)
    return varint(1 << 3) + varint(1) + field(2, field(1, key.encode()) + field(2, wrap(ltpc)))


@pytest.mark.parametrize("wrap", [lambda l: field(1, l), lambda l: field(2, field(1, field(1, l))), lambda l: field(2, field(2, field(1, l))), lambda l: field(3, field(1, l))])
def test_upstox_tick_decoder(wrap):
    assert decode_upstox(upstox_frame("NSE_FO|45450", 219.3, wrap)) == [("NSE_FO|45450", 219.3, None, None)]


def test_upstox_decoder_reads_best_bid_and_ask():
    ltpc = varint(1 << 3 | 1) + struct.pack("<d", 219.3)
    v3_quote = varint(1 << 3) + varint(650) + varint(2 << 3 | 1) + struct.pack("<d", 219.05) + varint(3 << 3) + varint(130) + varint(4 << 3 | 1) + struct.pack("<d", 219.45)
    second = varint(1 << 3) + varint(65) + varint(2 << 3 | 1) + struct.pack("<d", 218.9) + varint(3 << 3) + varint(65) + varint(4 << 3 | 1) + struct.pack("<d", 219.6)
    market_ff = field(1, ltpc) + field(2, field(1, v3_quote) + field(1, second))
    frame = varint(1 << 3) + varint(1) + field(2, field(1, b"NSE_FO|45450") + field(2, field(2, field(1, market_ff))))
    assert decode_upstox(frame) == [("NSE_FO|45450", 219.3, 219.05, 219.45)], "full mode: best level of marketLevel"
    greeks = field(1, ltpc) + field(2, v3_quote)
    frame = varint(1 << 3) + varint(1) + field(2, field(1, b"NSE_FO|45450") + field(2, field(3, greeks)))
    assert decode_upstox(frame) == [("NSE_FO|45450", 219.3, 219.05, 219.45)], "option_greeks mode: firstDepth"
    v2_quote = varint(1 << 3) + varint(650) + varint(2 << 3 | 1) + struct.pack("<d", 219.0) + varint(3 << 3) + varint(4) + varint(4 << 3) + varint(130) + varint(5 << 3 | 1) + struct.pack("<d", 219.5)
    frame = varint(1 << 3) + varint(1) + field(2, field(1, b"NSE_FO|1") + field(2, field(2, field(1, field(1, ltpc) + field(2, field(1, v2_quote))))))
    assert decode_upstox(frame) == [("NSE_FO|1", 219.3, 219.0, 219.5)], "older quote layout with prices at fields 2 and 5"
    empty_book = varint(2 << 3 | 1) + struct.pack("<d", 0.0) + varint(4 << 3 | 1) + struct.pack("<d", 0.0)
    frame = varint(1 << 3) + varint(1) + field(2, field(1, b"NSE_FO|2") + field(2, field(3, field(1, ltpc) + field(2, empty_book))))
    assert decode_upstox(frame) == [("NSE_FO|2", 219.3, None, None)], "no orders on a side shows as no price"


def test_angel_tick_decoder_converts_paise():
    frame = struct.pack("<BB25sqqq", 1, 2, b"45450", 7, 1740729552723, 21930)
    assert decode_angel(frame) == [("2|45450", 219.3, None, None)]
    assert decode_angel(b"short") == []


def test_angel_snap_quote_has_best_bid_and_ask():
    head = struct.pack("<BB25sqqq", 3, 2, b"45450", 7, 1740729552723, 21930)
    body = bytearray(379)
    body[:len(head)] = head
    levels = [(1, 650, 21905, 3), (1, 130, 21900, 1)] + [(1, 0, 0, 0)] * 3 + [(0, 65, 21945, 2), (0, 65, 21950, 1)] + [(0, 0, 0, 0)] * 3
    for number, level in enumerate(levels):
        struct.pack_into("<hqqh", body, 147 + number * 20, *level)
    assert decode_angel(bytes(body)) == [("2|45450", 219.3, 219.05, 219.45)]
    currency = bytearray(body)
    struct.pack_into("<BB25sqqq", currency, 0, 3, 13, b"1234", 7, 1, 928750000)
    struct.pack_into("<hqqh", currency, 147, 1, 1, 928700000, 1)
    struct.pack_into("<hqqh", currency, 147 + 5 * 20, 0, 1, 928800000, 1)
    assert decode_angel(bytes(currency)) == [("13|1234", 92.875, 92.87, 92.88)], "currency prices are in units of 1e-7"


def manager_for(workspace, broker, clock):
    return paper.ForwardManager(broker_factory=lambda name: broker, clock=lambda: clock["now"])


def test_first_tick_of_a_new_minute_closes_the_old_minute_and_fills():
    run = Runner()
    run.market(at("09:20", 10))
    run.market(at("09:21", 1))
    assert len(run.session.state["open"]) == 1
    assert run.session.state["open"][0]["signal"] == "09:20"


def test_manager_runs_ticks_and_reports_login_failure(workspace, monkeypatch):
    monkeypatch.setattr(paper, "SAVE_SECONDS", 0.0)
    broker, clock = FakeBroker(), {"now": at("09:19", 0)}
    manager = manager_for(workspace, broker, clock)
    session_id = manager.create("demo", "upstox", base_strategy(), ["NIFTY"], RATES)
    manager.pump()
    assert f"{DAY}|25000CE" in broker.feed.keys
    clock["now"] = at("09:20", 10)
    broker.feed.on_ticks([("SPOT", 25000.0)] + [(f"{DAY}|{k:g}{t}", quote(k, t)) for k in STRIKES for t in ("CE", "PE")])
    manager.pump()
    clock["now"] = at("09:21", 1)
    broker.feed.on_ticks([(f"{DAY}|25000{t}", 100.0) for t in ("CE", "PE")])
    manager.pump()
    state = paper.get_session(session_id, manager)
    assert state["open_positions"] == 1 and state["mode"] == "paper"
    assert manager.stop_session(session_id)
    assert paper.get_session(session_id)["status"] == "stopped" and paper.get_session(session_id)["closed_trades"] == 1


def test_manager_retries_outage_and_stops_on_expired_login(workspace):
    broker, clock = FakeBroker(), {"now": at("09:19", 0)}
    manager = manager_for(workspace, broker, clock)
    broker.fail = BrokerError("timeout")
    session_id = manager.create("demo", "upstox", base_strategy(), ["NIFTY"], RATES)
    manager.pump()
    assert "unavailable" in paper.get_session(session_id, manager)["message"]
    manager._retry_at.clear()
    broker.fail = AuthError("Upstox rejected the access token")
    manager.pump()
    assert paper.get_session(session_id, manager)["status"] == "error"


def test_outside_market_hours_no_broker_call_is_made(workspace):
    broker, clock = FakeBroker(), {"now": datetime(2026, 3, 7, 10, 0)}
    manager = manager_for(workspace, broker, clock)
    session_id = manager.create("demo", "upstox", base_strategy(), ["NIFTY"], RATES)
    broker.fail = BrokerError("should not be called")
    manager.pump()
    assert paper.get_session(session_id, manager)["message"] == "Market closed"

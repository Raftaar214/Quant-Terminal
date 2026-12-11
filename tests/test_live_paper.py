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


def four(ticks):
    return [tuple(t[:4]) for t in ticks]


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
    assert four(decode_upstox(upstox_frame("NSE_FO|45450", 219.3, wrap))) == [("NSE_FO|45450", 219.3, None, None)]


def test_upstox_decoder_reads_best_bid_and_ask():
    ltpc = varint(1 << 3 | 1) + struct.pack("<d", 219.3)
    v3_quote = varint(1 << 3) + varint(650) + varint(2 << 3 | 1) + struct.pack("<d", 219.05) + varint(3 << 3) + varint(130) + varint(4 << 3 | 1) + struct.pack("<d", 219.45)
    second = varint(1 << 3) + varint(65) + varint(2 << 3 | 1) + struct.pack("<d", 218.9) + varint(3 << 3) + varint(65) + varint(4 << 3 | 1) + struct.pack("<d", 219.6)
    market_ff = field(1, ltpc) + field(2, field(1, v3_quote) + field(1, second))
    frame = varint(1 << 3) + varint(1) + field(2, field(1, b"NSE_FO|45450") + field(2, field(2, field(1, market_ff))))
    assert four(decode_upstox(frame)) == [("NSE_FO|45450", 219.3, 219.05, 219.45)], "full mode: best level of marketLevel"
    greeks = field(1, ltpc) + field(2, v3_quote)
    frame = varint(1 << 3) + varint(1) + field(2, field(1, b"NSE_FO|45450") + field(2, field(3, greeks)))
    assert four(decode_upstox(frame)) == [("NSE_FO|45450", 219.3, 219.05, 219.45)], "option_greeks mode: firstDepth"
    v2_quote = varint(1 << 3) + varint(650) + varint(2 << 3 | 1) + struct.pack("<d", 219.0) + varint(3 << 3) + varint(4) + varint(4 << 3) + varint(130) + varint(5 << 3 | 1) + struct.pack("<d", 219.5)
    frame = varint(1 << 3) + varint(1) + field(2, field(1, b"NSE_FO|1") + field(2, field(2, field(1, field(1, ltpc) + field(2, field(1, v2_quote))))))
    assert four(decode_upstox(frame)) == [("NSE_FO|1", 219.3, 219.0, 219.5)], "older quote layout with prices at fields 2 and 5"
    empty_book = varint(2 << 3 | 1) + struct.pack("<d", 0.0) + varint(4 << 3 | 1) + struct.pack("<d", 0.0)
    frame = varint(1 << 3) + varint(1) + field(2, field(1, b"NSE_FO|2") + field(2, field(3, field(1, ltpc) + field(2, empty_book))))
    assert four(decode_upstox(frame)) == [("NSE_FO|2", 219.3, None, None)], "no orders on a side shows as no price"


def test_angel_tick_decoder_converts_paise():
    frame = struct.pack("<BB25sqqq", 1, 2, b"45450", 7, 1740729552723, 21930)
    assert four(decode_angel(frame)) == [("2|45450", 219.3, None, None)]
    assert four(decode_angel(b"short")) == []


def test_angel_snap_quote_has_best_bid_and_ask():
    head = struct.pack("<BB25sqqq", 3, 2, b"45450", 7, 1740729552723, 21930)
    body = bytearray(379)
    body[:len(head)] = head
    levels = [(1, 650, 21905, 3), (1, 130, 21900, 1)] + [(1, 0, 0, 0)] * 3 + [(0, 65, 21945, 2), (0, 65, 21950, 1)] + [(0, 0, 0, 0)] * 3
    for number, level in enumerate(levels):
        struct.pack_into("<hqqh", body, 147 + number * 20, *level)
    assert four(decode_angel(bytes(body))) == [("2|45450", 219.3, 219.05, 219.45)]
    currency = bytearray(body)
    struct.pack_into("<BB25sqqq", currency, 0, 3, 13, b"1234", 7, 1, 928750000)
    struct.pack_into("<hqqh", currency, 147, 1, 1, 928700000, 1)
    struct.pack_into("<hqqh", currency, 147 + 5 * 20, 0, 1, 928800000, 1)
    assert four(decode_angel(bytes(currency))) == [("13|1234", 92.875, 92.87, 92.88)], "currency prices are in units of 1e-7"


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


def test_one_leg_squared_off_by_hand_at_the_quote_and_the_rest_stays_open():
    run = Runner(costs={"slippage_pct": 1.0, "slippage_min_points": 0.0})
    position = run.enter()
    ce, pe = position["legs"]
    run.session.square_off_leg(at("10:00", 5), position, 0, 120.0)
    assert (ce["exit"], ce["reason"], ce["exit_ts"]) == (120.0, "manual_square_off", f"{DAY}T10:00:05"), "a sold leg buys back at the ask, no slippage on top"
    assert ce["exit_cost"] > 0 and "exit" not in pe and run.session.state["open"] == [position]
    assert "Squared off by hand: BUY 25000 CE @ 120.00 (ask)" in run.session.state["events"][-1]["text"]
    run.tick(at("10:01", 2), "25000PE", 80.0)
    assert pe["last"] == 80.0, "the other leg keeps streaming"
    run.session.square_off_leg(at("10:02", 0), position, 1, None)
    assert pe["exit"] == pytest.approx(80.0 * 1.01), "no quote: last price plus the strategy's slippage"
    closed = run.session.state["closed"][-1]
    assert not run.session.state["open"] and closed["exit_reason"] == "manual_square_off"
    assert closed["net_pnl"] == pytest.approx(closed["gross_pnl"] - closed["costs"])


def test_manager_squares_off_a_leg_at_the_streamed_quote(workspace, monkeypatch):
    monkeypatch.setattr(paper, "SAVE_SECONDS", 0.0)
    broker, clock = FakeBroker(), {"now": at("09:19", 0)}
    manager = manager_for(workspace, broker, clock)
    session_id = manager.create("demo", "upstox", base_strategy(), ["NIFTY"], RATES)
    manager.pump()
    clock["now"] = at("09:20", 10)
    broker.feed.on_ticks([("SPOT", 25000.0)] + [(f"{DAY}|{k:g}{t}", quote(k, t)) for k in STRIKES for t in ("CE", "PE")])
    manager.pump()
    clock["now"] = at("09:21", 1)
    broker.feed.on_ticks([(f"{DAY}|25000{t}", 100.0) for t in ("CE", "PE")])
    manager.pump()
    session, name = manager._sessions[session_id]
    key = manager._open_leg_keys(session)["1-1"]
    manager._quotes[(name, key)] = {"bid": 98.0, "ask": 98.5, "ltp": 98.2}
    clock["now"] = at("10:00", 0)
    assert manager.square_off_leg(session_id, "1-1") == {"leg": "1-1", "exit": 98.5, "at": "ask"}
    with pytest.raises(LookupError):
        manager.square_off_leg(session_id, "1-1")
    with pytest.raises(LookupError):
        manager.square_off_leg(session_id, "7-0")
    with pytest.raises(KeyError):
        manager.square_off_leg(999, "1-0")
    saved = paper.get_session(session_id, manager)
    assert saved["open_positions"] == 1 and saved["status"] in ("running", "waiting"), "the other leg and the test keep running"
    assert manager.stop_session(session_id)


# ------------------------------------------------------------------------------------------------ faults that must not stop the other tests
def test_a_database_error_does_not_stop_the_runner(workspace, monkeypatch):
    import sqlite3
    monkeypatch.setattr(paper, "SAVE_SECONDS", 0.0)
    broker, clock = FakeBroker(), {"now": at("09:19", 0)}
    manager = manager_for(workspace, broker, clock)
    session_id = manager.create("demo", "upstox", base_strategy(), ["NIFTY"], RATES)
    real = paper._save

    def locked(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(paper, "_save", locked)
    manager.pump()
    assert session_id in manager._sessions and manager._status[session_id][0] == "running"
    assert manager._sessions[session_id][0].dirty, "still waiting to be saved"
    monkeypatch.setattr(paper, "_save", real)
    manager._saved_at.clear()
    manager.pump()
    assert paper.get_session(session_id)["status"] == "running" and not manager._sessions[session_id][0].dirty


def test_the_runner_keeps_going_after_an_unexpected_error(workspace, monkeypatch):
    manager = manager_for(workspace, FakeBroker(), {"now": at("09:19", 0)})
    calls = []

    def pump(block=0.0):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        manager._stop.set()

    monkeypatch.setattr(manager, "pump", pump)
    manager._loop()
    assert len(calls) == 2


def test_one_unreadable_saved_test_does_not_block_the_others(workspace):
    broker, clock = FakeBroker(), {"now": at("09:19", 0)}
    first = manager_for(workspace, broker, clock)
    bad, good = (first.create(n, "upstox", base_strategy(), ["NIFTY"], RATES) for n in ("bad", "good"))
    with paper._db() as con:
        con.execute("UPDATE forward_sessions SET state_json='{broken' WHERE id=?", (bad,))
    second = manager_for(workspace, broker, clock)
    second._load_sessions()
    assert set(second._sessions) == {good}
    with paper._db() as con:
        row = con.execute("SELECT status, message FROM forward_sessions WHERE id=?", (bad,)).fetchone()
    assert row["status"] == "error" and "could not be loaded" in row["message"]


def test_a_file_error_while_preparing_the_day_is_retried(workspace):
    broker, clock = FakeBroker(), {"now": at("09:19", 0)}
    manager = manager_for(workspace, broker, clock)
    broker.fail = FileNotFoundError("instrument file is being replaced")
    session_id = manager.create("demo", "upstox", base_strategy(), ["NIFTY"], RATES)
    manager.pump()
    assert session_id in manager._sessions and "unavailable" in manager._status[session_id][1]
    broker.fail = None
    manager._retry_at.clear()
    manager.pump()
    assert manager._status[session_id][0] == "running"


def test_an_open_reader_of_the_database_does_not_hold_up_the_runner(workspace, monkeypatch):
    import sqlite3
    import time as clock_time
    monkeypatch.setattr(paper, "SAVE_SECONDS", 0.0)
    broker, clock = FakeBroker(), {"now": at("09:19", 0)}
    manager = manager_for(workspace, broker, clock)
    for n in range(40):
        manager.create(f"demo {n}", "upstox", base_strategy(), ["NIFTY"], RATES)
    reader = sqlite3.connect(paper.runtime_dir() / "app.db")
    cursor = reader.execute("SELECT * FROM forward_sessions ORDER BY id")
    cursor.fetchone()                                   # the read stays open while the runner saves
    began = clock_time.monotonic()
    manager.pump()
    took = clock_time.monotonic() - began
    reader.close()
    assert took < 10, f"saving waited {took:.1f} s for the reader"
    assert not any(session.dirty for session, _ in manager._sessions.values())


def test_a_low_memory_moment_does_not_stop_a_test_and_errors_are_named(workspace, monkeypatch):
    broker, clock = FakeBroker(), {"now": at("09:19", 0)}
    manager = manager_for(workspace, broker, clock)
    session_id = manager.create("demo", "upstox", base_strategy(), ["NIFTY"], RATES)
    manager.pump()
    session = manager._sessions[session_id][0]
    real = session.on_tick

    def raising(exc):
        def on_tick(*args):
            raise exc
        return on_tick

    session.on_tick = raising(MemoryError())
    broker.feed.on_ticks([("SPOT", 25000.0)])
    manager.pump()
    assert session_id in manager._sessions, "a low-memory moment is retried on the next tick"
    session.on_tick = real
    broker.feed.on_ticks([("SPOT", 25000.0)])
    manager.pump()
    assert manager._status[session_id][0] == "running"
    session.on_tick = raising(ValueError())
    broker.feed.on_ticks([("SPOT", 25000.0)])
    manager.pump()
    saved = paper.get_session(session_id)
    assert saved["status"] == "error" and "ValueError" in saved["message"]


class CandleBroker(FakeBroker):
    """Today's one-minute candles so far: flat at the usual quotes, with optional changes per (name, HH:MM)."""

    def __init__(self, upto="10:05", changes=None):
        super().__init__()
        self.upto, self.changes, self.asked = upto, changes or {}, []

    def intraday_candles(self, key, day):
        self.asked.append(key)
        name = key.split("|")[-1]
        out, minute = [], datetime.fromisoformat(f"{day}T09:15")
        while minute.strftime("%H:%M") <= self.upto:
            label = minute.strftime("%H:%M")
            price = 25000.0 if key == "SPOT" else quote(float(name[:-2]), name[-2:])
            bar = {"t": label, "o": price, "h": price, "l": price, "c": price, "v": 10.0}
            bar.update(self.changes.get((name, label), {}))
            out.append(bar)
            minute += timedelta(minutes=1)
        return out


def test_catch_up_replays_todays_missed_entries_from_candles():
    broker = CandleBroker(upto="10:05")
    session = paper.PaperSession(base_strategy(), ["NIFTY"], RATES)
    keys = session.catch_up(broker, lambda: at("10:06", 0), pause=0)
    state = session.state
    assert "SPOT" in keys and f"{DAY}|25000CE" in keys
    assert len(state["open"]) == 1 and state["open"][0]["signal"] == "09:20"
    assert state["open"][0]["legs"][0]["entry_ts"] == f"{DAY}T09:21:01"           # the open of the next minute, as the live fill
    assert state["closed_through"] == f"{DAY}T10:05:00"
    assert any(e["kind"] == "catch_up" and "09:15" in e["text"] and "10:05" in e["text"] for e in state["events"])
    assert not any(e["kind"] == "warning" for e in state["events"])


def test_catch_up_takes_the_stop_inside_a_candle_and_skips_the_minute_still_forming():
    changes = {("25000CE", "09:40"): {"h": 260.0, "c": 150.0}, ("25000CE", "10:06"): {"h": 999.0}}
    broker = CandleBroker(upto="10:06", changes=changes)
    session = paper.PaperSession(base_strategy(stop={"mode": "per_leg", "multiplier": 2.0}), ["NIFTY"], RATES)
    session.catch_up(broker, lambda: at("10:06", 30), pause=0)
    legs = {l["type"]: l for p in session.state["open"] + session.state["closed"] for l in p["legs"]}
    assert legs["CE"]["reason"] == "stop" and legs["CE"]["exit_ts"].startswith(f"{DAY}T09:40")
    assert "exit" not in legs["PE"]
    assert session.state["closed_through"] == f"{DAY}T10:05:00"                 # 10:06 is not closed yet: live ticks finish it


def test_manager_catch_up_starts_with_todays_positions_and_streams_their_keys(workspace):
    broker, clock = CandleBroker(upto="10:05"), {"now": at("10:06", 0)}
    manager = manager_for(workspace, broker, clock)
    session_id = manager.create("demo", "upstox", base_strategy(), ["NIFTY"], RATES, catch_up=True)
    manager.pump()
    assert f"{DAY}|25000CE" in broker.feed.keys
    state = paper.get_session(session_id, manager)
    assert state["open_positions"] == 1


def _leg(action, entry, last, qty=75, **extra):
    return {"action": action, "type": "CE", "strike": 25000, "qty": qty, "entry": entry, "last": last, "entry_cost": 10.0, **extra}


def test_pnl_splits_into_realised_and_unrealised_that_add_up_to_net():
    state = {"closed": [{"net_pnl": 500.0}],
             "open": [{"id": 7, "legs": [_leg("SELL", 100.0, 90.0),  # open: +750 - 10 entry cost
                                         _leg("SELL", 50.0, 60.0, exit=60.0, exit_cost=12.0, pnl=-750.0)]}]}  # exited leg: -750 - 12 - 10
    parts = paper.pnl_parts(state)
    assert parts == {"realised_pnl": round(500.0 - 772.0, 2), "unrealised_pnl": 740.0}
    assert paper.net_pnl(state) == round(parts["realised_pnl"] + parts["unrealised_pnl"], 2)


def test_delta_checks_flag_legs_entered_outside_their_rule_without_touching_them():
    strategy = base_strategy(legs={"preset": "custom", "list": [
        {"action": "SELL", "type": "CE", "lots": 1, "strike": {"rule": "delta", "delta": 20, "tolerance": 5, "match": "nearest_ge"}},
        {"action": "SELL", "type": "PE", "lots": 1, "strike": {"rule": "delta", "delta": 20, "tolerance": 5, "match": "closest"}}]})
    spec = paper.with_symbols(paper.parse_strategy(strategy), ["NIFTY"])
    position = {"id": 3, "structure": 0, "legs": [{"entry_delta": 0.168}, {"entry_delta": 0.168}]}
    state = {"open": [position], "closed": [{"id": 1, "structure": 0, "legs": [{"entry_delta": 0.233}, {"entry_delta": 0.262}]}]}
    checks = paper.delta_checks(spec, state)
    assert checks["3-0"] == {"delta": 16.8, "rule": "15 to 25", "ok": True}
    assert checks["3-1"] == {"delta": 16.8, "rule": "15 to 25", "ok": True}
    assert checks["1-0"]["ok"] is True and checks["1-1"]["ok"] is False
    assert position["legs"][0] == {"entry_delta": 0.168}


def _held(entry, exit_=None, qty=65):
    leg = {"action": "SELL", "type": "CE", "strike": 26000, "qty": qty, "entry": 10.0, "last": 10.0, "entry_cost": 1.0, "entry_ts": entry}
    if exit_:
        leg.update(exit=5.0, exit_ts=exit_, exit_cost=1.0, pnl=325.0, reason="stop")
    return leg


def test_peak_margin_comes_from_the_positions_held_together_on_each_day():
    strategy = base_strategy(capital=None, margin_per_structure=[280000])
    params = {"kind": "strategy", "strategy": strategy, "symbols": ["NIFTY"]}
    first = {"id": 1, "symbol": "NIFTY", "expiry": "2026-12-08", "structure": 0, "fill_ts": "2026-12-08T09:21:01",
             "legs": [_held("2026-12-08T09:21:01", "2026-12-08T10:15:00"), _held("2026-12-08T09:21:01", "2026-12-08T10:15:00")]}
    second = {"id": 2, "symbol": "NIFTY", "expiry": "2026-12-08", "structure": 0, "fill_ts": "2026-12-08T09:31:01",
              "legs": [_held("2026-12-08T09:31:01", "2026-12-08T09:40:00"), _held("2026-12-08T09:31:01", "2026-12-08T15:39:00")]}
    third = {"id": 3, "symbol": "NIFTY", "expiry": "2026-12-15", "structure": 0, "fill_ts": "2026-12-15T09:21:01",
             "legs": [_held("2026-12-15T09:21:01", "2026-12-15T11:00:00"), _held("2026-12-15T09:21:01", "2026-12-15T11:00:00")]}
    held_on = {"id": 4, "symbol": "NIFTY", "expiry": "2026-12-15", "structure": 0, "fill_ts": "2026-12-15T10:30:01",
               "legs": [_held("2026-12-15T10:30:01"), _held("2026-12-15T10:30:01")]}    # still open now
    state = {"open": [held_on], "closed": [first, second, third], "spot": {}, "day": "2026-12-15", "capital_today": 0.0}
    assert paper.margin_peaks(params, state) == {"2026-12-08": 560000.0, "2026-12-15": 560000.0}
    capital_only = {**params, "strategy": base_strategy()}
    assert paper.margin_peaks(capital_only, {**state, "open": [], "closed": [first]}) is not None


def test_a_day_outside_the_entry_days_says_so_in_the_log():
    session = paper.PaperSession(base_strategy(entry_days={"dte": [0]}), ["NIFTY"], RATES)
    assert session._entry_allowed("2026-12-09", "2026-12-15") is False
    session.log_no_entry_day(datetime(2026, 12, 9, 9, 15), "NIFTY", "2026-12-15", "2026-12-09")
    assert session.state["events"][-1]["text"] == "NIFTY: no entries today. Expiry 2026-12-15 is 4 trading days away; the strategy enters 0 trading days before expiry."

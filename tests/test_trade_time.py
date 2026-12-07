"""One-minute candles are built by the exchange's trade time of each tick, not by when the PC received it. A tick that
arrives just after the minute turns but carries a trade from the minute before belongs to that earlier minute.
Every price here is synthetic. No order is ever sent to a broker."""
from __future__ import annotations

import struct
from datetime import datetime, timedelta

from app import algos, paper
from app.brokers.feeds import decode_angel, decode_upstox
from test_algos import RATES, Run, at, field, fake_info, make_plan, varint

IST_MS = lambda moment: int((moment - timedelta(hours=5, minutes=30) - datetime(1970, 1, 1)).total_seconds() * 1000)


def ms(hhmm, second=0.0):
    return at(hhmm) + timedelta(seconds=second)


# ------------------------------------------------------------------------------------------------ feeds carry the trade time
def test_upstox_tick_carries_the_last_trade_time():
    stamp = IST_MS(ms("09:20", 59.9))
    ltpc = varint(1 << 3 | 1) + struct.pack("<d", 7788.0) + varint(2 << 3) + varint(stamp)
    frame = varint(1 << 3) + varint(1) + field(2, field(1, b"MCX_FO|1") + field(2, field(1, ltpc)))
    (tick,) = decode_upstox(frame)
    assert tick[4]["ltt"] == stamp


def test_angel_tick_carries_the_exchange_time():
    stamp = IST_MS(ms("09:20", 59.9))
    body = bytearray(51)
    struct.pack_into("<BB25sqqq", body, 0, 1, 5, b"1", 7, stamp, 778800)
    (tick,) = decode_angel(bytes(body))
    assert tick[4]["ltt"] == stamp


def test_trade_time_is_ist_and_absent_or_bad_values_give_none():
    assert paper.trade_time({"ltt": IST_MS(ms("09:20", 59.9))}) == ms("09:20", 59.9)
    assert paper.trade_time({}) is None and paper.trade_time(None) is None and paper.trade_time({"ltt": 1}) is None


def test_manager_hands_the_trade_time_to_algo_sessions(workspace, monkeypatch):
    from test_feed_subscriptions import Broker
    monkeypatch.setattr(algos, "resolve_day", lambda plan, today: fake_info())
    broker = Broker()
    manager = paper.ForwardManager(broker_factory=lambda name: broker, clock=lambda: ms("09:21", 0.4))
    plan = make_plan("orb")
    session_id = manager.create(plan["name"], "upstox", plan, ["NIFTY"], RATES, None, kind="algo")
    manager.pump()
    session = manager._sessions[session_id][0]
    seen = []
    real = session.on_tick
    session.on_tick = lambda moment, key, price, traded=None: (seen.append((moment, key, traded)), real(moment, key, price, traded))
    broker.feed.on_ticks([("IDX", 25525.0, None, None, {"ltt": IST_MS(ms("09:20", 59.9))}), ("FUT", 25545.0, None, None, {})])
    manager.pump()
    assert seen == [(ms("09:21", 0.4), "IDX", ms("09:20", 59.9)), (ms("09:21", 0.4), "FUT", None)]


# ------------------------------------------------------------------------------------------------ candles by trade time
class Ref:
    def __init__(self, algo="orb", **params):
        self.run = Run(algo, **params)
        self.s = self.run.session
        self.ref = self.s.state["algo"]["keys"]["ref"]

    def tick(self, received, price, traded=None):
        self.s.on_tick(received, self.ref, price, traded)
        self.s.advance(received)

    def candle(self, label):
        a = self.s.state["algo"]
        return next((c for c in a["candles"] + ([a["forming"]] if a["forming"] else []) if c["t"] == label), None)


def test_a_late_trade_of_the_old_minute_stays_in_that_minute():
    r = Ref()
    r.tick(ms("09:20", 1), 100.0, ms("09:20", 0.9))
    r.tick(ms("09:21", 0.4), 103.0, ms("09:20", 59.9))
    r.tick(ms("09:21", 1.2), 101.0, ms("09:21", 0.8))
    old, new = r.candle("09:20"), r.candle("09:21")
    assert (old["h"], old["c"]) == (103.0, 103.0)
    assert (new["o"], new["h"], new["l"]) == (101.0, 101.0, 101.0), "the new minute opens at its own first trade"


def test_a_trade_older_than_a_finished_minute_is_not_added():
    r = Ref()
    r.tick(ms("09:20", 1), 100.0, ms("09:20", 0.9))
    r.tick(ms("09:21", 1), 101.0, ms("09:21", 0.9))
    r.tick(ms("09:21", 2), 90.0, ms("09:20", 59.0))
    assert r.candle("09:20")["l"] == 100.0 and r.candle("09:21")["l"] == 101.0


def test_the_clock_closes_a_minute_only_after_two_seconds():
    r = Ref()
    r.tick(ms("09:20", 1), 100.0, ms("09:20", 0.9))
    r.s.advance(ms("09:21", 1))
    assert r.s.state["algo"]["forming"]["t"] == "09:20", "a trade of 09:20 can still arrive"
    r.tick(ms("09:21", 1.5), 99.0, ms("09:20", 59.8))
    r.s.advance(ms("09:21", 2.5))
    assert r.s.state["algo"]["forming"] is None and r.candle("09:20")["l"] == 99.0


def test_without_a_trade_time_the_receive_time_is_used():
    r = Ref()
    r.tick(ms("09:20", 1), 100.0)
    r.tick(ms("09:21", 0.4), 103.0)
    assert r.candle("09:20")["h"] == 100.0 and r.candle("09:21")["o"] == 103.0
    r.s.advance(ms("09:22", 0))
    assert r.s.state["algo"]["forming"] is None, "no trade times seen: minutes close by the clock at once"


def test_a_trade_time_far_from_the_receive_time_is_not_trusted():
    r = Ref()
    r.tick(ms("09:20", 1), 100.0, ms("09:20", 0.9))
    r.tick(ms("09:21", 5), 104.0, ms("09:10", 0))
    assert r.candle("09:21")["o"] == 104.0


def test_orb_range_waits_for_the_last_trade_of_the_range():
    r = Ref()
    o = r.s.state["algo"]["orb"]
    for minute in range(15, 30):
        r.tick(ms(f"09:{minute}", 1), 100.0, ms(f"09:{minute}", 0.9))
    r.s.advance(ms("09:30", 0.5))
    assert not o["ready"], "the 09:29 minute may still get trades"
    r.tick(ms("09:30", 0.7), 112.0, ms("09:29", 59.9))
    r.tick(ms("09:30", 2.5), 105.0, ms("09:30", 2.0))
    assert o["ready"] and o["high"] == 112.0


def test_mother_bar_waits_for_the_last_trade_of_its_minute():
    r = Ref("mother", candle_min=5)
    for minute in range(15, 20):
        r.tick(ms(f"09:{minute}", 1), 100.0, ms(f"09:{minute}", 0.9))
    r.s.advance(ms("09:20", 0.5))
    r.tick(ms("09:20", 0.8), 95.0, ms("09:19", 59.9))
    r.tick(ms("09:20", 3), 100.0, ms("09:20", 2.0))
    bars = r.s._mother_all(ms("09:20", 3))
    assert bars[-1]["t"] == "09:15" and bars[-1]["l"] == 95.0 and bars[-1]["n"] == 5

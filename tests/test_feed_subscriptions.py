"""Live feed subscriptions follow what is in use: tokens are subscribed when legs are added and unsubscribed when
legs are removed, a page closes, or a forward test stops, unless something else still uses them."""
from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from app import paper
from app.brokers.feeds import AngelFeed, UpstoxFeed
from test_live_paper import DAY, FakeBroker, at


class Socket:
    def __init__(self):
        self.sent = []

    def send_binary(self, data):
        self.sent.append(json.loads(data))

    def send(self, data):
        self.sent.append(json.loads(data))


def messages(socket):
    out = [(m.get("method") or m.get("action"), sorted(m["data"]["instrumentKeys"]) if "data" in m else m["params"]["tokenList"]) for m in socket.sent]
    socket.sent.clear()
    return out


def test_upstox_feed_subscribes_and_unsubscribes_as_legs_change():
    feed, socket = UpstoxFeed(lambda: "", lambda ticks: None, lambda text: None), Socket()
    one = ["NSE_FO|1"]
    two = one + ["NSE_FO|2"]
    four = two + ["NSE_FO|3", "NSE_FO|4"]
    feed.set_keys(one)
    feed._sync(socket)
    assert messages(socket) == [("sub", ["NSE_FO|1"])]
    feed.set_keys(two)
    feed._sync(socket)
    assert messages(socket) == [("sub", ["NSE_FO|2"])], "1 to 2 legs subscribes only the new token"
    feed.set_keys(four)
    feed._sync(socket)
    assert messages(socket) == [("sub", ["NSE_FO|3", "NSE_FO|4"])], "2 to 4 legs subscribes two more"
    feed.set_keys(one)
    feed._sync(socket)
    assert messages(socket) == [("unsub", ["NSE_FO|2", "NSE_FO|3", "NSE_FO|4"])], "back to 1 leg unsubscribes three tokens"
    feed._sync(socket)
    assert messages(socket) == [], "nothing is sent when nothing changed"
    assert feed._sent == {"NSE_FO|1"} and feed._full == {"NSE_FO|1"}


def test_angel_feed_unsubscribes_with_action_zero():
    feed, socket = AngelFeed(lambda: {}, lambda ticks: None, lambda text: None), Socket()
    feed.set_keys(["2|101", "2|102", "5|201"])
    feed._sync(socket)
    feed.set_keys(["2|101"])
    feed._sync(socket)
    first, second = socket.sent
    assert first["action"] == 1 and first["params"]["mode"] == 3
    assert second["action"] == 0 and second["params"]["mode"] == 3
    assert sorted((t["exchangeType"], tuple(t["tokens"])) for t in second["params"]["tokenList"]) == [(2, ("102",)), (5, ("201",))]


class Feed:
    def __init__(self):
        self.keys = set()

    def set_keys(self, keys):
        self.keys = set(keys)

    def subscribe(self, keys):
        self.keys |= set(keys)

    def start(self):
        pass

    def stop(self):
        pass


class Broker(FakeBroker):
    def tick_feed(self, on_ticks, on_status):
        self.feed = Feed()
        self.feed.on_ticks = on_ticks
        on_status("connected")
        return self.feed

    def quotes(self, keys):
        return {k: {"bid": 1.0, "ask": 2.0, "ltp": 1.5} for k in keys}


def test_shared_tokens_stay_until_nobody_needs_them():
    broker = Broker()
    manager = paper.ForwardManager(broker_factory=lambda name: broker, clock=lambda: at("10:00"))
    manager.claim("upstox", "quotes:1", ["A", "B", "C", "D"])
    manager.claim("upstox", "session:7", ["B", "X"])
    assert broker.feed.keys == {"A", "B", "C", "D", "X"}
    manager.claim("upstox", "quotes:1", ["A", "B"])
    assert broker.feed.keys == {"A", "B", "X"}, "C and D are dropped, B stays"
    manager.release("quotes:1")
    assert broker.feed.keys == {"B", "X"}, "the page closed; the forward test still needs B"
    manager.release("session:7")
    assert broker.feed.keys == set()
    manager.release("session:7")       # releasing twice is harmless


def test_builder_page_subscriptions_follow_its_legs(workspace, monkeypatch):
    import app.main as main
    broker = Broker()
    manager = paper.ForwardManager(broker_factory=lambda name: broker, clock=lambda: at("10:00"))
    monkeypatch.setattr(main, "manager", manager)
    monkeypatch.setattr(main.secure_store, "describe", lambda name: {"id": name, "configured": True})
    with TestClient(main.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as http:
        with http.websocket_connect("ws://localhost/api/quotes/live") as page:
            page.send_json({"broker": "upstox", "keys": ["L1"]})
            page.receive_json()
            assert manager.streamed("upstox") == {"L1"}
            page.send_json({"broker": "upstox", "keys": ["L1", "L2", "L3", "L4"]})
            for _ in range(50):
                if manager.streamed("upstox") == {"L1", "L2", "L3", "L4"}:
                    break
                time.sleep(0.02)
            assert broker.feed.keys == {"L1", "L2", "L3", "L4"}
            page.send_json({"broker": "upstox", "keys": ["L1", "L2"]})
            for _ in range(50):
                if manager.streamed("upstox") == {"L1", "L2"}:
                    break
                time.sleep(0.02)
            assert broker.feed.keys == {"L1", "L2"}, "4 to 2 legs unsubscribes two tokens"
        for _ in range(100):
            if not manager.streamed("upstox"):
                break
            time.sleep(0.02)
        assert broker.feed.keys == set(), "closing the page releases its tokens"


def test_stopped_and_deleted_tests_release_their_tokens(workspace, monkeypatch):
    from conftest import base_strategy
    from test_live_paper import RATES
    monkeypatch.setattr(paper, "SAVE_SECONDS", 0.0)
    broker = Broker()
    clock = {"now": at("09:19", 0)}
    manager = paper.ForwardManager(broker_factory=lambda name: broker, clock=lambda: clock["now"])
    first = manager.create("a", "upstox", base_strategy(name="a"), ["NIFTY"], RATES)
    second = manager.create("b", "upstox", base_strategy(name="b"), ["NIFTY"], RATES)
    manager.pump()
    chain = {"SPOT"} | {f"{DAY}|{k:g}{t}" for k in (24800, 24900, 25000, 25100, 25200) for t in ("CE", "PE")}
    assert broker.feed.keys == chain
    manager.claim("upstox", "quotes:1", ["OTHER"])
    assert manager.stop_session(first)
    assert broker.feed.keys == chain | {"OTHER"}, "the second test still uses the same chain"
    assert manager.delete_session(second)
    assert broker.feed.keys == {"OTHER"}

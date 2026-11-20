"""Manual forward tests from ready-made structures, deleting forward tests, and the margin estimate for them."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import manual, paper
from app.engine import estimate_margin
from app.strategy_spec import SpecError, parse_strategy
from test_live_paper import DAY, RATES, STRIKES, FakeBroker, at, quote


@pytest.fixture()
def client(workspace, monkeypatch):
    from app.main import app
    (workspace / "strategies" / "json").mkdir(parents=True)
    monkeypatch.setenv("QT_STRATEGIES_DIR", str(workspace / "strategies"))
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as test_client:
        yield test_client


@pytest.fixture()
def manager(monkeypatch):
    import app.main as main
    monkeypatch.setattr(paper, "SAVE_SECONDS", 0.0)
    broker, clock = FakeBroker(), {"now": at("09:19", 0)}
    forward = paper.ForwardManager(broker_factory=lambda name: broker, clock=lambda: clock["now"])
    monkeypatch.setattr(main, "manager", forward)
    return forward, broker, clock


def feed(forward, broker, clock, minute, second=5):
    clock["now"] = at(minute, second)
    broker.feed.on_ticks([("SPOT", 25000.0)] + [(f"{DAY}|{k:g}{t}", quote(k, t)) for k in STRIKES for t in ("CE", "PE")])
    forward.pump()


@pytest.mark.parametrize("template", list(manual.TEMPLATES))
def test_every_template_is_a_valid_strategy(template):
    document = manual.build(template, ["NIFTY", "SENSEX"])
    spec = parse_strategy(document)
    item = manual.TEMPLATES[template]
    assert [(leg.action, leg.type) for leg in spec.groups[0].legs] == [(a, t) for a, t, _, _ in item["legs"]]
    assert spec.exit_kind == "to_expiry" and spec.settle_at is None, "hold to expiry settles at market close, not a fixed earlier time"
    assert [s.symbol for s in spec.symbols] == ["NIFTY", "SENSEX"] and spec.capital == 200000
    assert document["strategy"]["name"] == item["label"] and "manual" in document["strategy"]["tags"]


def test_template_strikes_and_options():
    fly = manual.build("long_butterfly", ["NIFTY"], distance=3)["strategy"]["legs"]["list"]
    assert [(l["action"], l["lots"], l["strike"]["n"]) for l in fly] == [("BUY", 1, -3), ("SELL", 2, 0), ("BUY", 1, 3)]
    iron = manual.build("short_iron_butterfly", ["SENSEX"])["strategy"]["legs"]["list"]
    assert sorted(l["strike"]["n"] for l in iron) == [0, 0, 4, 4]
    neutral = manual.build("delta_neutral_short", ["NIFTY"], delta=25)["strategy"]
    assert {l["strike"]["delta"] for l in neutral["legs"]["list"]} == {25}
    assert neutral["delta_exit"] == {"mode": "multiple", "multiple": 2}
    assert manual.build("delta_neutral_long", ["NIFTY"])["strategy"]["delta_exit"] == {"mode": "none"}
    timed = manual.build("short_straddle", ["NIFTY"], exit_mode="intraday", exit_time="15:35", stop_loss=3000, target_pct=50, entry_dte=[], name="My straddle")
    spec = parse_strategy(timed)
    assert spec.intraday_at == "15:35" and spec.stop_mode == "points" and spec.stop_amount == 3000
    assert spec.target_mode == "credit_pct" and spec.target_pct == 0.5 and spec.entry_dte == () and spec.name == "My straddle"
    with pytest.raises(SpecError, match="receives premium"):
        manual.build("long_straddle", ["NIFTY"], target_pct=50)
    with pytest.raises(SpecError, match="Unknown manual strategy"):
        manual.build("calendar", ["NIFTY"])
    with pytest.raises(SpecError, match="at least 1 strike"):
        manual.build("short_strangle", ["NIFTY"], distance=0)
    with pytest.raises(SpecError, match="Exit time must be after"):
        manual.build("short_straddle", ["NIFTY"], exit_mode="intraday", exit_time="09:10")


def test_manual_forward_test_runs_and_settles_at_market_close(client, manager):
    forward, broker, clock = manager
    templates = client.get("/api/forward/templates").json()
    assert {t["id"] for t in templates} == set(manual.TEMPLATES)
    response = client.post("/api/forward/manual", json={"template": "short_iron_butterfly", "broker": "upstox", "symbols": ["NIFTY"], "distance": 2, "capital": 500000})
    assert response.status_code == 200, response.text
    session_id = response.json()["id"]
    forward.pump()
    for minute in ("09:20", "09:21"):
        feed(forward, broker, clock, minute)
    shown = client.get(f"/api/forward/{session_id}").json()
    assert shown["strategy"] == "Short iron butterfly" and shown["manual"] and shown["strategy_file"] is None
    legs = sorted((l["action"], l["type"], l["strike"]) for l in shown["open"][0]["legs"])
    # the test chain lists strikes 100 points apart, so 2 strikes from ATM is 200 points
    assert legs == [("BUY", "CE", 25200.0), ("BUY", "PE", 24800.0), ("SELL", "CE", 25000.0), ("SELL", "PE", 25000.0)]
    # fully hedged, so the estimate is the maximum loss plus exposure on the two sold legs, not naked SPAN
    assert shown["margin_used"] < 0.045 * 25000 * 65 * 2
    feed(forward, broker, clock, "15:21")
    assert client.get(f"/api/forward/{session_id}").json()["open_positions"] == 1, "a manual test must not exit at 15:20"
    feed(forward, broker, clock, "15:30")
    done = client.get(f"/api/forward/{session_id}").json()
    assert done["open_positions"] == 0 and done["closed"][0]["exit_reason"].startswith("expiry")
    assert done["closed"][0]["exit_ts"].startswith(f"{DAY}T15:29"), "settles on the session's last bar (15:29 in March 2026, 15:39 from 3 Aug 2026)"


def test_manual_request_errors(client, manager):
    bad = client.post("/api/forward/manual", json={"template": "long_strangle", "broker": "upstox", "symbols": ["NIFTY"], "target_pct": 40})
    assert bad.status_code == 422 and "premium" in bad.json()["detail"]
    assert client.post("/api/forward/manual", json={"template": "short_straddle", "broker": "nobody", "symbols": ["NIFTY"]}).status_code == 422
    assert client.post("/api/forward/manual", json={"template": "short_straddle", "broker": "upstox", "symbols": ["NOPE"]}).status_code == 422


def test_delete_forward_test(client, manager):
    forward, broker, clock = manager
    first = client.post("/api/forward/manual", json={"template": "short_straddle", "broker": "upstox", "symbols": ["NIFTY"], "entry_dte": []}).json()["id"]
    second = client.post("/api/forward/manual", json={"template": "long_straddle", "broker": "upstox", "symbols": ["NIFTY"]}).json()["id"]
    forward.pump()
    feed(forward, broker, clock, "09:20")
    feed(forward, broker, clock, "09:21")
    assert client.delete(f"/api/forward/{first}").json() == {"deleted": True}
    assert [s["id"] for s in client.get("/api/forward").json()] == [second]
    assert client.get(f"/api/forward/{first}").status_code == 404
    assert client.delete(f"/api/forward/{first}").status_code == 404
    feed(forward, broker, clock, "09:22")   # the deleted test no longer receives ticks or writes to the database
    assert forward.live_snapshot(first) is None and client.get(f"/api/forward/{first}").status_code == 404
    with paper._db() as con:
        assert con.execute("SELECT COUNT(*) FROM forward_sessions WHERE id=?", (first,)).fetchone()[0] == 0


def test_margin_estimate_for_debit_structures():
    lot = 65
    long_fly = [{"action": "BUY", "type": "CE", "strike": 24800, "qty": lot, "price": 260}, {"action": "SELL", "type": "CE", "strike": 25000, "qty": 2 * lot, "price": 120},
                {"action": "BUY", "type": "CE", "strike": 25200, "qty": lot, "price": 40}]
    debit = (260 + 40 - 2 * 120) * lot
    assert estimate_margin("NIFTY", long_fly, 25000) == pytest.approx(debit + 0.02 * 25000 * 2 * lot)
    short_fly = [dict(l, action="SELL" if l["action"] == "BUY" else "BUY") for l in long_fly]
    assert estimate_margin("NIFTY", short_fly, 25000) == pytest.approx((200 * lot - debit) + 0.02 * 25000 * 2 * lot)
    long_iron = [{"action": "SELL", "type": "PE", "strike": 24800, "qty": lot, "price": 90}, {"action": "BUY", "type": "PE", "strike": 25000, "qty": lot, "price": 170},
                 {"action": "BUY", "type": "CE", "strike": 25000, "qty": lot, "price": 190}, {"action": "SELL", "type": "CE", "strike": 25200, "qty": lot, "price": 110}]
    assert estimate_margin("NIFTY", long_iron, 25000) == pytest.approx(160 * lot + 0.02 * 25000 * 2 * lot)
    long_straddle = [{"action": "BUY", "type": t, "strike": 25000, "qty": lot, "price": 150} for t in ("CE", "PE")]
    assert estimate_margin("NIFTY", long_straddle, 25000) == pytest.approx(300 * lot)

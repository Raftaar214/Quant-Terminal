"""Excel reports and the live price stream for forward tests."""
from __future__ import annotations

import io
import time
import zipfile

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from starlette.websockets import WebSocketDisconnect

from app import paper
from conftest import base_strategy, flat_market, write_bars
from test_live_paper import DAY, RATES, STRIKES, FakeBroker, at, quote

SHEETS = ["Summary", "Daily", "Trades", "Legs", "Monthly", "Weekly", "Yearly", "Parameters"]


def summary_rows(book):
    return {row[0]: row[1] for row in book["Summary"].iter_rows(min_row=1, max_col=2, values_only=True) if row[0]}


def charts_in(content: bytes) -> int:
    return sum(1 for name in zipfile.ZipFile(io.BytesIO(content)).namelist() if name.startswith("xl/charts/chart"))


@pytest.fixture()
def client(workspace, monkeypatch):
    from app.main import app
    (workspace / "strategies" / "json").mkdir(parents=True)
    monkeypatch.setenv("QT_STRATEGIES_DIR", str(workspace / "strategies"))
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as test_client:
        yield test_client


def running_session(monkeypatch):
    import app.main as main
    main.manager.shutdown()        # the app's own runner must not also pick up the test created below
    monkeypatch.setattr(paper, "SAVE_SECONDS", 0.0)
    broker, clock = FakeBroker(), {"now": at("09:19", 0)}
    manager = paper.ForwardManager(broker_factory=lambda name: broker, clock=lambda: clock["now"])
    monkeypatch.setattr(main, "manager", manager)
    session_id = manager.create("Paper test", "upstox", base_strategy(name="delta 0dte"), ["NIFTY"], RATES)
    manager.pump()
    for minute, second in (("09:20", 10), ("09:21", 1)):
        clock["now"] = at(minute, second)
        broker.feed.on_ticks([("SPOT", 25000.0)] + [(f"{DAY}|{k:g}{t}", quote(k, t)) for k in STRIKES for t in ("CE", "PE")])
        manager.pump()
    return manager, broker, clock, session_id


def test_backtest_excel_report(client, workspace):
    write_bars(workspace, "NIFTY", *flat_market())
    strategy_id = client.post("/api/strategies", json={"strategy": base_strategy(name="delta 0dte")}).json()["id"]
    job_id = client.post("/api/backtests", json={"strategy_id": strategy_id, "date_from": "2026-03-03", "date_to": "2026-03-03"}).json()["id"]
    for _ in range(200):
        if client.get(f"/api/backtests/{job_id}").json()["status"] not in ("queued", "running"):
            break
        time.sleep(0.05)
    response = client.get(f"/api/backtests/{job_id}/report.xlsx")
    assert response.status_code == 200 and response.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert "delta_0dte_backtest" in response.headers["content-disposition"]
    book = load_workbook(io.BytesIO(response.content))
    assert book.sheetnames == SHEETS + ["Skipped entries"]
    rows = summary_rows(book)
    assert book["Summary"]["A1"].value == "Backtest report" and rows["Strategy"] == f"delta 0dte · run #{job_id}"
    assert book["Trades"].max_row == 2 and book["Daily"].max_row == 2 and book["Trades"]["F2"].value.startswith("SELL")
    assert {"Max drawdown", "Sharpe", "Stop-hit rate", "Worst intraday %", "Longest drawdown (days)"} <= set(rows)
    assert book["Daily"]["E2"].number_format.startswith('"₹"') and book["Daily"].freeze_panes == "A2"
    assert charts_in(response.content) == 3
    page = client.get(f"/api/backtests/{job_id}/report.html")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert "delta_0dte_backtest" in page.headers["content-disposition"] and page.headers["content-disposition"].endswith('.html"')
    text = page.text
    for part in ("<h1>delta 0dte · run #", "Day-wise P&amp;L (1 days)", "Trades (1 entries)", "Monthly P&amp;L (with ROI on capital)", "All metrics",
                 "Strategy parameters", "Toggle dark / light"):
        assert part in text, part


def test_forward_list_shows_strategy_name_and_live_stream(client, monkeypatch):
    manager, broker, clock, session_id = running_session(monkeypatch)
    listed = client.get("/api/forward").json()[0]
    assert listed["strategy"] == "delta 0dte" and listed["open_positions"] == 1
    with client.websocket_connect(f"ws://localhost/api/forward/{session_id}/live") as socket:
        first = socket.receive_json()
        assert first["shape"] == listed["shape"] and len(first["legs"]) == 2
        clock["now"] = at("09:30", 5)
        broker.feed.on_ticks([(f"{DAY}|25000CE", 160.0)])
        manager.pump()
        second = socket.receive_json()
        key = next(k for k, v in second["legs"].items() if v[0] == 160.0)
        assert second["legs"][key][1] == pytest.approx(-(160.0 - 100.0) * 65)
        assert second["net_pnl"] < first["net_pnl"]


def test_ltp_is_saved_on_every_tick_not_only_at_minute_close(client, monkeypatch):
    manager, broker, clock, session_id = running_session(monkeypatch)
    for second, price in ((5, 111.0), (6, 112.5), (7, 109.0)):
        clock["now"] = at("09:30", second)
        broker.feed.on_ticks([(f"{DAY}|25000CE", price)])
        manager.pump()
        shown = client.get(f"/api/forward/{session_id}").json()
        ce = next(l for l in shown["open"][0]["legs"] if l["type"] == "CE")
        assert ce["last"] == price, "the saved LTP must follow each tick within the same minute"


def test_margin_used_and_utilisation(client, monkeypatch, workspace):
    import app.main as main
    main.manager.shutdown()        # the app's own runner must not also pick up the test created below
    monkeypatch.setattr(paper, "SAVE_SECONDS", 0.0)
    broker, clock = FakeBroker(), {"now": at("09:19", 0)}
    manager = paper.ForwardManager(broker_factory=lambda name: broker, clock=lambda: clock["now"])
    monkeypatch.setattr(main, "manager", manager)
    strategy = base_strategy(name="margin test", capital=None, margin_per_qty=3000.0,
                             schedule=[{"start": "09:20", "end": "09:20", "every_min": 1}, {"start": "10:20", "end": "10:20", "every_min": 1}])
    session_id = manager.create("x", "upstox", strategy, ["NIFTY"], RATES)
    manager.pump()
    for minute, second in (("09:20", 10), ("09:21", 1)):
        clock["now"] = at(minute, second)
        broker.feed.on_ticks([("SPOT", 25000.0)] + [(f"{DAY}|{k:g}{t}", quote(k, t)) for k in STRIKES for t in ("CE", "PE")])
        manager.pump()
    shown = client.get(f"/api/forward/{session_id}").json()
    allocated = 3000.0 * 65 * 2 * 2          # margin per qty x lot x 2 legs x 2 scheduled entries
    assert shown["margin_allocated"] == pytest.approx(allocated)
    assert shown["margin_used"] == pytest.approx(3000.0 * 65 * 2)
    assert shown["margin_utilisation"] == pytest.approx(50.0)
    assert manager.live_snapshot(session_id)["margin_utilisation"] == pytest.approx(50.0)

    write_bars(workspace, "NIFTY", *flat_market())
    strategy_id = client.post("/api/strategies", json={"strategy": strategy}).json()["id"]
    job_id = client.post("/api/backtests", json={"strategy_id": strategy_id, "date_from": "2026-03-03", "date_to": "2026-03-03"}).json()["id"]
    for _ in range(200):
        job = client.get(f"/api/backtests/{job_id}").json()
        if job["status"] not in ("queued", "running"):
            break
        time.sleep(0.05)
    assert job["metrics"]["peak_margin"] == pytest.approx(allocated)
    assert job["metrics"]["peak_utilisation_pct"] == pytest.approx(100.0)


def test_capital_only_strategy_gets_an_estimated_margin(client, monkeypatch):
    manager, broker, clock, session_id = running_session(monkeypatch)
    shown = client.get(f"/api/forward/{session_id}").json()
    # 0DTE short straddle at 25000, 100 each: worst loss within a 9.15% move (2287.5 - 200 points) plus 2% + 2% exposure on both
    expected = (0.0915 * 25000 - 200) * 65 + (0.02 + 0.02) * 25000 * 65 * 2
    assert shown["margin_basis"] == "estimated"
    assert shown["margin_used"] == pytest.approx(expected)
    assert shown["margin_utilisation"] == pytest.approx(100 * expected / 1_000_000, abs=0.01)


def test_margin_estimate_rules():
    from app.engine import estimate_margin
    butterfly = [{"action": "BUY", "type": "PE", "strike": 24800, "qty": 65, "price": 90}, {"action": "SELL", "type": "PE", "strike": 25000, "qty": 65, "price": 170},
                 {"action": "SELL", "type": "CE", "strike": 25000, "qty": 65, "price": 190}, {"action": "BUY", "type": "CE", "strike": 25200, "qty": 65, "price": 110}]
    # fully hedged: risk is the maximum loss (width less net premium); both sold options add 2% exposure margin
    assert estimate_margin("NIFTY", butterfly) == pytest.approx((200 - 160) * 65 + 0.02 * 25000 * 65 * 2)
    sensex_fly = [{"action": "BUY", "type": "PE", "strike": 82000, "qty": 20, "price": 127.85}, {"action": "SELL", "type": "PE", "strike": 82200, "qty": 20, "price": 209.2},
                  {"action": "SELL", "type": "CE", "strike": 82200, "qty": 20, "price": 199.9}, {"action": "BUY", "type": "CE", "strike": 82400, "qty": 20, "price": 117.25}]
    assert estimate_margin("SENSEX", sensex_fly, 82276.58) == pytest.approx(720 + 0.02 * 82276.58 * 20 * 2)
    # the Sensibull screen for the same trade on its expiry day shows a standalone margin of 1.31L
    assert estimate_margin("SENSEX", sensex_fly, 82276.58, expiry_day=True) == pytest.approx(720 + 0.04 * 82276.58 * 20 * 2)
    assert 1.30e5 < estimate_margin("SENSEX", sensex_fly, 82276.58, expiry_day=True) < 1.34e5
    # crude short put: a 10% fall costs 600 - 80 points x 100; exposure 1%, no extra on MCX expiry days
    assert estimate_margin("CRUDEOIL", [{"action": "SELL", "type": "PE", "strike": 6000, "qty": 100, "price": 80}], expiry_day=True) == pytest.approx((600 - 80) * 100 + 0.01 * 6000 * 100)
    assert estimate_margin("NIFTY", [{"action": "BUY", "type": "CE", "strike": 25000, "qty": 65, "price": 100}]) == pytest.approx(6500)
    naked_and_hedged = [{"action": "SELL", "type": "CE", "strike": 25000, "qty": 130, "price": 100}, {"action": "BUY", "type": "CE", "strike": 25300, "qty": 65, "price": 30}]
    up = 0.0915 * 25000                                   # 9.15% rise: two sold calls lose, the bought call 300 higher gains
    assert estimate_margin("NIFTY", naked_and_hedged, 25000) == pytest.approx((up - 100) * 130 - (up - 300 - 30) * 65 + 0.02 * 25000 * 130)
    wrong_side = [{"action": "SELL", "type": "CE", "strike": 25000, "qty": 65, "price": 100}, {"action": "BUY", "type": "CE", "strike": 24900, "qty": 65, "price": 160}]
    # a sold call covered by a bought call at a lower strike is a debit spread: its risk is the net premium paid
    assert estimate_margin("NIFTY", wrong_side, 25000) == pytest.approx(0.02 * 25000 * 65 + 60 * 65)
    assert estimate_margin("CRUDEOIL", [{"action": "SELL", "type": "PE", "strike": 6000, "qty": 100, "price": 80}]) == pytest.approx((600 - 80) * 100 + 0.01 * 6000 * 100)


def test_fixed_capital_is_the_allocation_after_entries_close_for_the_day():
    state = {"capital_today": 0.0, "open": [{"symbol": "SENSEX", "expiry": "2026-11-19", "structure": 0, "legs": [
        {"action": "BUY", "type": "PE", "strike": 82000, "qty": 20, "entry": 127.85, "last": 98.0},
        {"action": "SELL", "type": "PE", "strike": 82200, "qty": 20, "entry": 209.2, "last": 171.25},
        {"action": "SELL", "type": "CE", "strike": 82200, "qty": 20, "entry": 199.9, "last": 183.0},
        {"action": "BUY", "type": "CE", "strike": 82400, "qty": 20, "entry": 117.25, "last": 102.4}]}]}
    strategy = base_strategy(name="Short Iron Butterfly v2", capital=200000.0)
    shown = paper.margin_status(strategy, ["SENSEX"], state)
    # margined at today's prices (98, 171.25, 183, 102.4): max loss (200 - 153.85) x 20; no spot known, so the strikes stand in
    used = (200 - (171.25 + 183 - 98 - 102.4)) * 20 + 0.02 * 82200 * 20 * 2
    assert shown["margin_allocated"] == 200000.0 and shown["margin_used"] == pytest.approx(used)
    assert shown["margin_utilisation"] == pytest.approx(round(100 * used / 200000, 2))
    margin_strategy = base_strategy(capital=None, margin_per_qty=10000.0)
    assert paper.margin_status(margin_strategy, ["SENSEX"], state)["margin_allocated"] == pytest.approx(10000.0 * 20 * 2)


def test_forward_shows_the_strategy_file(client, monkeypatch):
    import app.main as main
    manager, broker, clock, session_id = running_session(monkeypatch)
    with paper._db() as con:
        params = con.execute("SELECT params_json FROM forward_sessions WHERE id=?", (session_id,)).fetchone()[0]
    assert '"strategy_id": null' in params
    second = manager.create("x", "upstox", base_strategy(name="0dte v2"), ["NIFTY"], RATES, "json:0dte-v2_v38.strategy.json")
    listed = {s["id"]: s for s in client.get("/api/forward").json()}
    assert listed[second]["strategy"] == "0dte v2" and listed[second]["strategy_file"] == "0dte-v2_v38.strategy.json"
    assert listed[session_id]["strategy_file"] is None


def test_backtest_without_margin_settings_reports_estimated_peak(client, workspace):
    write_bars(workspace, "NIFTY", *flat_market())
    strategy_id = client.post("/api/strategies", json={"strategy": base_strategy(name="capital only")}).json()["id"]
    job_id = client.post("/api/backtests", json={"strategy_id": strategy_id, "date_from": "2026-03-03", "date_to": "2026-03-03"}).json()["id"]
    for _ in range(200):
        job = client.get(f"/api/backtests/{job_id}").json()
        if job["status"] not in ("queued", "running"):
            break
        time.sleep(0.05)
    assert job["metrics"]["margin_basis"] == "estimated"
    assert job["metrics"]["peak_margin"] == pytest.approx((0.0915 * 25000 - 200) * 65 + 0.04 * 25000 * 65 * 2)   # 0DTE straddle: 9.15% move less premium, 4% exposure on both


def test_forward_excel_report_while_running_and_after_stop(client, monkeypatch):
    manager, broker, clock, session_id = running_session(monkeypatch)
    running = client.get(f"/api/forward/{session_id}/report.xlsx")
    assert running.status_code == 200
    book = load_workbook(io.BytesIO(running.content))
    assert book["Open positions"].max_row == 3 and book["Summary"]["A1"].value == "Forward test report"
    assert summary_rows(book)["Strategy"] == f"delta 0dte · paper test #{session_id}"
    page = client.get(f"/api/forward/{session_id}/report.html")
    assert page.status_code == 200 and "Open positions (2)" in page.text and "SELL 25000CE" in page.text and "Day-wise P&amp;L (1 days)" in page.text
    assert manager.stop_session(session_id)
    stopped = load_workbook(io.BytesIO(client.get(f"/api/forward/{session_id}/report.xlsx").content))
    assert stopped["Trades"].max_row == 2 and stopped["Open positions"].max_row == 1
    assert stopped["Trades"]["I2"].value == "session_stopped" and stopped["Legs"].max_row == 3
    assert all(name in stopped.sheetnames for name in SHEETS)
    page = client.get(f"/api/forward/{session_id}/report.html").text
    assert "Trades (1 entries)" in page and "session stopped" in page
    assert client.get("/api/forward/999/report.html").status_code == 404


def test_live_stream_requires_access_from_other_devices(workspace):
    from app.main import app
    with TestClient(app, base_url="http://localhost", client=("203.0.113.9", 50000)) as remote:
        with pytest.raises(WebSocketDisconnect):
            with remote.websocket_connect("ws://localhost/api/forward/1/live") as socket:
                socket.receive_json()

"""API, credential storage, broker adapters and paper trading."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import secure_store, strategy_library
from app.brokers import AngelOneBroker, AuthError, BrokerError, UpstoxBroker
from app.config import PROJECT_ROOT
from conftest import base_strategy, flat_market, write_bars


@pytest.fixture()
def client(workspace, monkeypatch):
    from app.main import app
    (workspace / "strategies" / "json").mkdir(parents=True)
    (workspace / "strategies" / "py").mkdir(parents=True)
    monkeypatch.setenv("QT_STRATEGIES_DIR", str(workspace / "strategies"))
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as test_client:
        yield test_client


@pytest.fixture()
def remote(workspace):
    from app import network
    from app.main import app
    network._failures.clear()
    with TestClient(app, base_url="http://localhost", client=("203.0.113.9", 50000), follow_redirects=False) as test_client:
        yield test_client


def test_other_devices_need_the_access_key(remote):
    assert remote.get("/api/brokers").status_code == 401
    page = remote.get("/")
    assert page.status_code == 303 and page.headers["location"] == "/login"
    assert remote.get("/login").status_code == 200 and remote.get("/static/app.css").status_code == 200
    assert remote.get("/static/app.js").status_code == 303
    assert remote.post("/api/code/files", json={"name": "x.py", "source": "print(1)"}).status_code == 401
    assert remote.post("/api/access", json={"key": "wrong"}).status_code == 401
    assert remote.get("/api/brokers").status_code == 401


def test_correct_key_opens_the_app_without_exposing_it(remote):
    from app import network
    granted = remote.post("/api/access", json={"key": network.access_key()})
    assert granted.status_code == 200
    cookie = granted.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and network.access_key().lower() not in cookie
    assert remote.get("/api/brokers").status_code == 200
    assert "access_key" not in remote.get("/api/network").json()


def test_repeated_wrong_keys_lock_the_device(remote):
    from app import network
    for _ in range(network.MAX_FAILURES):
        assert remote.post("/api/access", json={"key": "wrong"}).status_code == 401
    assert remote.post("/api/access", json={"key": network.access_key()}).status_code == 429


def test_system_ip_address_is_accepted(client, monkeypatch):
    from app import network
    monkeypatch.setattr(network, "system_ips", lambda: ["192.168.1.50"])
    headers = {"Host": "192.168.1.50:8010", "Origin": "http://192.168.1.50:8010"}
    assert client.get("/api/brokers", headers=headers).status_code == 200
    assert client.get("/api/brokers", headers={"Host": "192.168.1.51:8010"}).status_code == 403
    assert client.get("/api/network").json()["access_key"] == network.access_key()


def saved(client, **changes):
    response = client.post("/api/strategies", json={"strategy": base_strategy(**changes)})
    assert response.status_code == 200, response.text
    return response.json()


def wait_for(client, job_id):
    for _ in range(200):
        job = client.get(f"/api/backtests/{job_id}").json()
        if job["status"] not in ("queued", "running"):
            return job
        time.sleep(0.05)
    raise AssertionError("backtest did not finish")


def test_backtest_without_data_says_data_not_found(client):
    response = client.post("/api/backtests", json={"strategy_id": saved(client)["id"], "date_from": "2026-03-03", "date_to": "2026-03-03"})
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "DATA_NOT_FOUND" and body["detail"] == "Data not found" and body["missing"]
    assert client.get("/api/backtests").json() == []


def test_full_backtest_through_api(client, workspace):
    write_bars(workspace, "NIFTY", *flat_market())
    created = client.post("/api/backtests", json={"strategy_id": saved(client)["id"], "date_from": "2026-03-03", "date_to": "2026-03-03"})
    assert created.status_code == 200, created.text
    job = wait_for(client, created.json()["id"])
    assert job["status"] == "done", job
    assert job["metrics"]["entries"] == 1 and len(job["daily"]) == 1
    trades = client.get(f"/api/backtests/{job['id']}/trades").json()
    assert trades["total"] == 1
    export = client.get(f"/api/backtests/{job['id']}/export/trades.csv")
    assert export.status_code == 200 and "net_pnl" in export.text


def test_invalid_requests_are_rejected(client):
    bad = client.post("/api/strategies", json={"strategy": base_strategy(stop={"mode": "magic"})})
    assert bad.status_code == 422 and "stop mode" in bad.json()["detail"]
    order = client.post("/api/backtests", json={"strategy_id": saved(client)["id"], "date_from": "2026-03-04", "date_to": "2026-03-03"})
    assert order.status_code == 422
    assert client.put("/api/settings", json={"cost_rates": {"options": {"buy": -1, "sell": 0.1}}}).status_code == 422


def test_backtest_requires_a_saved_strategy(client):
    unsaved = client.post("/api/backtests", json={"strategy": base_strategy(), "date_from": "2026-03-03", "date_to": "2026-03-03"})
    assert unsaved.status_code == 422
    missing = client.post("/api/backtests", json={"strategy_id": "json:never-saved.strategy.json", "date_from": "2026-03-03", "date_to": "2026-03-03"})
    assert missing.status_code == 422


def test_saving_changed_settings_creates_numbered_versions(client, workspace):
    first = saved(client, name="delta 0dte")
    assert (first["name"], first["created"]) == ("delta 0dte", True)
    second = saved(client, name="delta 0dte", lots_per_entry=2)
    third = saved(client, name="delta 0dte v2", lots_per_entry=3)
    assert (second["name"], third["name"]) == ("delta 0dte v2", "delta 0dte v3")
    repeat = saved(client, name="delta 0dte v3", lots_per_entry=3)
    assert repeat["created"] is False and repeat["id"] == third["id"]
    files = sorted(p.name for p in (workspace / "strategies" / "json").glob("*.json"))
    assert files == ["delta-0dte-v2.strategy.json", "delta-0dte-v3.strategy.json", "delta-0dte.strategy.json"]
    assert client.get(f"/api/strategies/{first['id']}").json()["lots_per_entry"] == 1
    stored = json.loads((workspace / "strategies" / "json" / "delta-0dte-v2.strategy.json").read_text(encoding="utf-8"))
    assert stored["format"] == "bt-strategy-config" and stored["strategy"]["name"] == "delta 0dte v2"


def test_backtest_uses_costs_from_settings_only(client, workspace):
    write_bars(workspace, "NIFTY", *flat_market())
    zero = {"equity_delivery": {"buy": 0, "sell": 0}, "futures": {"buy": 0, "sell": 0}, "options": {"buy": 0, "sell": 0}}
    created = client.post("/api/backtests", json={"strategy_id": saved(client)["id"], "date_from": "2026-03-03", "date_to": "2026-03-03", "cost_rates": zero})
    job = wait_for(client, created.json()["id"])
    assert job["metrics"]["costs"] > 0


def test_requests_from_other_sites_are_blocked(client):
    assert client.get("/api/brokers", headers={"Host": "evil.example"}).status_code == 403
    assert client.get("/api/brokers", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.get("/api/brokers", headers={"Origin": "http://localhost:8010"}).status_code == 200


def test_credentials_are_encrypted_and_never_returned(client, workspace):
    secrets = {"api_key": "KEY-abc-123", "api_secret": "SECRET-def-456", "client_id": "A123", "pin": "9876", "totp_secret": "JBSWY3DPEHPK3PXP"}
    saved = client.put("/api/brokers/angelone", json=secrets)
    assert saved.status_code == 200 and saved.json()["configured"] is True
    listing = client.get("/api/brokers").text
    for name in ("KEY-abc-123", "SECRET-def-456", "9876", "JBSWY3DPEHPK3PXP"):
        assert name not in listing
    for file in (workspace / "runtime").rglob("*"):
        if file.is_file():
            blob = file.read_bytes()
            for name in ("KEY-abc-123", "SECRET-def-456", "JBSWY3DPEHPK3PXP"):
                assert name.encode() not in blob, file
    assert secure_store.credentials("angelone")["pin"] == "9876"
    # A blank field keeps the saved value.
    client.put("/api/brokers/angelone", json={"api_key": "", "pin": "1111"})
    kept = secure_store.credentials("angelone")
    assert kept["api_key"] == "KEY-abc-123" and kept["pin"] == "1111"
    assert client.put("/api/brokers/upstox", json={"access_token": ""}).status_code == 422
    assert client.delete("/api/brokers/angelone").json()["configured"] is False


def test_no_order_routes_exist_in_broker_code():
    text = "\n".join(p.read_text(encoding="utf-8") for p in (PROJECT_ROOT / "app" / "brokers").glob("*.py"))
    text += (PROJECT_ROOT / "app" / "paper.py").read_text(encoding="utf-8") + (PROJECT_ROOT / "app" / "code_runner.py").read_text(encoding="utf-8")
    assert not re.search(r"placeOrder|place_order|/order/v\d*/place|order/place|modifyOrder|cancelOrder", text)


def upstox_handler(request: httpx.Request) -> httpx.Response:
    assert request.headers["authorization"] == "Bearer good"
    if request.url.path.endswith("/user/profile"):
        return httpx.Response(200, json={"status": "success", "data": {"user_id": "AB1"}})
    if request.url.path.endswith("/option/contract"):
        return httpx.Response(200, json={"status": "success", "data": [{"expiry": "2026-03-10"}, {"expiry": "2026-03-03"}, {"expiry": "2026-03-03"}]})
    return httpx.Response(200, json={"status": "success", "data": [
        {"strike_price": 25100, "underlying_spot_price": 25010.5, "call_options": {"market_data": {"ltp": 50.5}}, "put_options": {"market_data": {"ltp": 0}}},
        {"strike_price": 25000, "underlying_spot_price": 25010.5, "call_options": {"market_data": {"ltp": 90}}, "put_options": {"market_data": {"ltp": 80}}}]})


def test_upstox_adapter():
    broker = UpstoxBroker({"access_token": "good"}, transport=httpx.MockTransport(upstox_handler))
    assert "AB1" in broker.test_connection()
    assert broker.expiries("NIFTY") == ["2026-03-03", "2026-03-10"]
    chain = broker.chain("NIFTY", "2026-03-03")
    assert chain.strikes.tolist() == [25000.0, 25100.0] and chain.spot == 25010.5 and chain.ce[1] == 50.5 and np.isnan(chain.pe[1])


def test_upstox_read_only_token_passes_on_market_data():
    def handler(request):
        if request.url.path.endswith("/user/profile"):
            return httpx.Response(403, json={"status": "error", "errors": [{"message": "static IP required"}]})
        return httpx.Response(200, json={"status": "success", "data": [{"expiry": "2026-03-03"}]})
    message = UpstoxBroker({"access_token": "analytics"}, transport=httpx.MockTransport(handler)).test_connection()
    assert "read-only token" in message


def test_upstox_expired_token_is_reported():
    broker = UpstoxBroker({"access_token": "bad"}, transport=httpx.MockTransport(lambda r: httpx.Response(401, json={"status": "error"})))
    with pytest.raises(AuthError, match="expired"):
        broker.test_connection()
    with pytest.raises(AuthError):
        UpstoxBroker({})


def test_broker_outage_is_a_broker_error():
    def down(request):
        raise httpx.ConnectError("offline")
    with pytest.raises(BrokerError, match="could not be reached"):
        UpstoxBroker({"access_token": "x"}, transport=httpx.MockTransport(down)).chain("NIFTY", "2026-03-03")


def test_angel_adapter_logs_in_and_reads_chain(workspace):
    master = [
        {"token": "101", "symbol": "NIFTY03MAR2625000CE", "name": "NIFTY", "expiry": "03MAR2026", "strike": "2500000.000000", "instrumenttype": "OPTIDX", "exch_seg": "NFO"},
        {"token": "102", "symbol": "NIFTY03MAR2625000PE", "name": "NIFTY", "expiry": "03MAR2026", "strike": "2500000.000000", "instrumenttype": "OPTIDX", "exch_seg": "NFO"},
        {"token": "999", "symbol": "NIFTY", "name": "NIFTY", "expiry": "", "strike": "-1", "instrumenttype": "AMXIDX", "exch_seg": "NSE"},
    ]
    seen = []

    def handler(request):
        path = request.url.path
        seen.append(path)
        if path.endswith("OpenAPIScripMaster.json"):
            return httpx.Response(200, json=master)
        if path.endswith("loginByPassword"):
            body = json.loads(request.content)
            assert body["clientcode"] == "A1" and body["password"] == "1234" and len(body["totp"]) == 6
            assert request.headers["x-privatekey"] == "key"
            return httpx.Response(200, json={"status": True, "data": {"jwtToken": "tok"}})
        assert request.headers["authorization"] == "Bearer tok"
        tokens = json.loads(request.content)["exchangeTokens"]
        if "NSE" in tokens:
            return httpx.Response(200, json={"status": True, "data": {"fetched": [{"symbolToken": "99926000", "ltp": 25005.0}]}})
        return httpx.Response(200, json={"status": True, "data": {"fetched": [{"symbolToken": "101", "ltp": 95.0}, {"symbolToken": "102", "ltp": 90.0}]}})

    broker = AngelOneBroker({"api_key": "key", "client_id": "A1", "pin": "1234", "totp_secret": "JBSWY3DPEHPK3PXP"}, transport=httpx.MockTransport(handler))
    assert broker.expiries("NIFTY") == ["2026-03-03"]
    chain = broker.chain("NIFTY", "2026-03-03")
    assert chain.spot == 25005.0 and chain.strikes.tolist() == [25000.0] and chain.ce[0] == 95.0 and chain.pe[0] == 90.0


def test_project_strategies_load_and_butterfly_json_matches_python():
    items = {i["id"]: i for i in strategy_library.list_strategies()}
    for key in ("json:0dte-v2_v32.strategy.json", "json:0dte-v2_v38.strategy.json", "json:short_iron_butterfly.strategy.json", "py:short_iron_butterfly.py", "py:zero_dte_v2.py"):
        assert items[key]["supported"], items[key]
    assert strategy_library.get_strategy("json:short_iron_butterfly.strategy.json") == strategy_library.get_strategy("py:short_iron_butterfly.py")
    with pytest.raises(Exception):
        strategy_library.get_strategy("json:..\\..\\secret.json")

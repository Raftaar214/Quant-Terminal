"""Strategy analysis and ready-made strategies, checked against Sensibull screens for NIFTY (lot 65, expiry 23 Nov 2026,
taken on 20 Nov 2026 around 10:25 with three days to expiry)."""
from __future__ import annotations

import gzip
import json
import math
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app import analytics, instrument_file, readymade
from app.strategy_spec import SpecError

NOW = datetime(2026, 11, 20, 10, 25)
EXPIRY = "2026-11-23"
IST = timezone(timedelta(hours=5, minutes=30))


def leg(side, kind, strike, price, lots=1):
    return {"action": "BUY" if side == "B" else "SELL", "type": kind, "strike": float(strike), "expiry": EXPIRY, "segment": "NSE_FO", "qty": 65 * lots,
            "lots": lots, "price": price, "underlying": "NIFTY", "underlying_type": "INDEX"}


# (name, spot, legs, Sensibull: max profit, max loss, breakevens, risk/reward, POP %, standalone margin, standalone funds)
SENSIBULL = [
    ("Short Straddle", 25508.65, [("S", "PE", 25500, 141.4), ("S", "CE", 25500, 118.2)], 16874, None, (25240, 25760), None, 56, 202000, 219000),
    ("Short Iron Butterfly", 25505.70, [("B", "PE", 25300, 62.35), ("S", "PE", 25500, 141.45), ("S", "CE", 25500, 118.3), ("B", "CE", 25700, 49.05)],
     9643, -3357, (25352, 25648), 0.35, 35, 69439, 86322),
    ("Short Strangle", 25481.25, [("S", "PE", 25300, 67.1), ("S", "CE", 25700, 43.3)], 7176, None, (25190, 25810), None, 64, 199000, 206000),
    ("Short Iron Condor", 25501.30, [("B", "PE", 25100, 25.2), ("S", "PE", 25300, 62.75), ("S", "CE", 25700, 47.45), ("B", "CE", 25900, 16.9)],
     4427, -8574, (25232, 25768), 1.9, 58, 74018, 81203),
    ("Long Straddle", 25509.05, [("B", "PE", 25500, 135.35), ("B", "CE", 25500, 121.0)], None, -16663, (25244, 25756), None, 44, 16663, 16663),
    ("Long Iron Butterfly", 25521.20, [("B", "PE", 25500, 134.6), ("S", "PE", 25300, 58.35), ("S", "CE", 25700, 50.85), ("B", "CE", 25500, 122.65)],
     3377, -9623, (25352, 25648), 2.8, 65, 75959, 83057),
    ("Long Strangle", 25524.30, [("B", "PE", 25300, 53.5), ("B", "CE", 25700, 53.75)], None, -6971, (25193, 25807), None, 36, 6971, 6971),
]


@pytest.mark.parametrize("name, spot, raw, max_profit, max_loss, breakevens, risk_reward, pop, margin, funds", SENSIBULL, ids=[c[0] for c in SENSIBULL])
def test_matches_sensibull(name, spot, raw, max_profit, max_loss, breakevens, risk_reward, pop, margin, funds):
    r = analytics.analyse([leg(*x) for x in raw], spot, NOW, forward=spot + 3)
    # exact: these follow from the prices alone
    # Sensibull rounds halves away from zero: 4426.5 shows as 4,427 and -8573.5 as -8,574
    half_up = lambda v: None if v is None else int(math.copysign(math.floor(abs(v) + 0.5), v))
    assert half_up(r["max_profit"]) == max_profit
    assert half_up(r["max_loss"]) == max_loss
    assert tuple(round(b["price"]) for b in r["breakevens"]) == breakevens
    if risk_reward is not None:
        assert r["risk_reward"] == pytest.approx(risk_reward, abs=0.06)
    # estimates: POP within 2.5 points, margin and funds within 1.5%
    assert r["pop"] == pytest.approx(pop, abs=2.5)
    assert r["margin"] == pytest.approx(margin, rel=0.015)
    assert r["funds"] == pytest.approx(funds, rel=0.015)


def test_premium_price_values_and_percentages():
    r = analytics.analyse([leg("S", "PE", 25500, 141.4), leg("S", "CE", 25500, 118.2)], 25508.65, NOW, forward=25512.09)
    assert (r["premium"], r["premium_side"], r["price"]) == (pytest.approx(16874), "get", pytest.approx(259.6))
    # Sensibull: intrinsic value -786 and time value -16,088 against the futures price 25512.09
    assert r["intrinsic_value"] == pytest.approx(-786, abs=1) and r["time_value"] == pytest.approx(-16088, abs=1)
    assert r["max_profit_pct"] == pytest.approx(100 * 16874 / r["margin"], abs=0.1)
    assert [b["pct"] for b in r["breakevens"]] == [pytest.approx(-1.05, abs=0.01), pytest.approx(0.98, abs=0.01)]
    assert r["margin_expiry_day"] == pytest.approx(r["margin"] + 0.02 * 25508.65 * 65 * 2)
    assert r["days"] == pytest.approx(3.22, abs=0.01) and 13 < r["iv"] < 14.5
    long = analytics.analyse([leg("B", "PE", 25500, 135.35), leg("B", "CE", 25500, 121.0)], 25509.05, NOW)
    assert (long["premium"], long["premium_side"], long["price"]) == (pytest.approx(-16662.75), "pay", pytest.approx(-256.35))


def test_payoff_chart_and_sd_levels():
    r = analytics.analyse([leg("S", "PE", 25500, 141.4), leg("S", "CE", 25500, 118.2)], 25508.65, NOW)
    chart = r["chart"]
    assert len(chart["price"]) == len(chart["expiry"]) == len(chart["today"]) > 200
    at = chart["price"].index(25500.0)
    assert chart["expiry"][at] == pytest.approx(16874), "the expiry payoff peaks at the sold strike"
    assert chart["today"][at] < chart["expiry"][at], "today the options still hold time value"
    sd = chart["sd"]
    assert float(sd["-2"]) < float(sd["-1"]) < 25508.65 < float(sd["1"]) < float(sd["2"])


def test_unlimited_sides_ratio_and_futures():
    ratio = analytics.analyse([leg("B", "CE", 25500, 120), leg("S", "CE", 25700, 50, lots=2)], 25500, NOW)
    assert ratio["max_profit"] == pytest.approx((200 - 120 + 100) * 65) and ratio["max_loss"] is None
    synthetic = analytics.analyse([leg("B", "CE", 25500, 120), leg("S", "PE", 25500, 115)], 25500, NOW)
    assert synthetic["max_profit"] is None and synthetic["max_loss"] == pytest.approx(-(25500 + 5) * 65, rel=1e-6)   # at zero: the put's full strike plus the 5 net debit
    future = dict(leg("S", "CE", 0, 25510), type="FUT", strike=0.0)
    covered = analytics.analyse([future, leg("S", "PE", 25500, 140)], 25500, NOW)
    assert covered["max_loss"] is None, "short future and short put lose without limit as the price rises"


def test_calendar_spread_uses_later_leg_value():
    near = leg("S", "CE", 25500, 118)
    far = dict(leg("B", "CE", 25500, 300), expiry="2026-12-29")
    r = analytics.analyse([near, far], 25500, NOW)
    assert r["expiry"] == EXPIRY and r["max_profit"] > 0 and r["max_loss"] < 0
    assert len(r["breakevens"]) == 2 and r["breakevens"][0]["price"] < 25500 < r["breakevens"][1]["price"]


def test_analysis_refuses_bad_input():
    with pytest.raises(ValueError, match="price"):
        analytics.analyse([leg("S", "CE", 25500, 118)], 0, NOW)
    with pytest.raises(ValueError, match="same underlying"):
        analytics.analyse([leg("S", "CE", 25500, 118), dict(leg("S", "CE", 82000, 200), underlying="SENSEX")], 25500, NOW)


# ---------- ready-made strategies ----------

def chain_rows():
    ms = int(datetime.fromisoformat(f"{EXPIRY}T15:30:00").replace(tzinfo=IST).timestamp() * 1000)
    rows = []
    for strike in range(24500, 26501, 50):
        for kind in ("CE", "PE"):
            rows.append({"segment": "NSE_FO", "name": "NIFTY", "exchange": "NSE", "expiry": ms, "instrument_type": kind, "underlying_symbol": "NIFTY",
                         "instrument_key": f"NSE_FO|{strike}{kind}", "exchange_token": str(strike), "lot_size": 65, "qty_multiplier": 1.0,
                         "underlying_key": "NSE_INDEX|Nifty 50", "underlying_type": "INDEX", "trading_symbol": f"NIFTY {strike} {kind} 23 NOV 26", "strike_price": float(strike)})
    return rows


class _Today(date):
    """The instrument file hides expired contracts; these tests run as on 20 Nov 2026, before the 23 Nov expiry."""

    @classmethod
    def today(cls):
        return cls(2026, 11, 20)


@pytest.fixture()
def chain(workspace, monkeypatch):
    monkeypatch.setattr(instrument_file, "date", _Today)
    body = gzip.compress(json.dumps(chain_rows()).encode())
    instrument_file.refresh("upstox", transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body)))


def strikes(result):
    return [(l["action"][0], l["type"], l["strike"], l["lots"]) for l in result["legs"]]


@pytest.mark.parametrize("template, spot, expected", [
    ("short_straddle", 25508.65, [("S", "PE", 25500, 1), ("S", "CE", 25500, 1)]),
    ("short_iron_butterfly", 25505.70, [("B", "PE", 25300, 1), ("S", "PE", 25500, 1), ("S", "CE", 25500, 1), ("B", "CE", 25700, 1)]),
    ("short_strangle", 25481.25, [("S", "PE", 25300, 1), ("S", "CE", 25700, 1)]),
    ("short_iron_condor", 25501.30, [("B", "PE", 25100, 1), ("S", "PE", 25300, 1), ("S", "CE", 25700, 1), ("B", "CE", 25900, 1)]),
    ("long_straddle", 25509.05, [("B", "PE", 25500, 1), ("B", "CE", 25500, 1)]),
    ("long_iron_butterfly", 25521.20, [("B", "PE", 25500, 1), ("S", "PE", 25300, 1), ("S", "CE", 25700, 1), ("B", "CE", 25500, 1)]),
    ("long_strangle", 25524.30, [("B", "PE", 25300, 1), ("B", "CE", 25700, 1)]),
    ("long_iron_condor", 25527.95, [("B", "PE", 25350, 1), ("S", "PE", 25150, 1), ("S", "CE", 25950, 1), ("B", "CE", 25750, 1)]),
])
def test_ready_made_legs_match_sensibull(chain, template, spot, expected):
    result = readymade.build(template, "NSE_FO", "NIFTY", EXPIRY, spot)
    assert strikes(result) == expected
    assert result["step"] == 50 and result["expiry"] == EXPIRY


def test_ready_made_controls(chain):
    base = readymade.build("short_iron_condor", "NSE_FO", "NIFTY", "", 25500, width=600, hedge=100, shift=2, multiplier=3)
    # shift 2 steps moves the centre to 25600; width 600 puts the sold strikes 300 either side, hedge 100 beyond them
    assert strikes(base) == [("B", "PE", 25200, 3), ("S", "PE", 25300, 3), ("S", "CE", 25900, 3), ("B", "CE", 26000, 3)]
    assert base["expiry"] == EXPIRY, "blank expiry takes the nearest"
    edge = readymade.build("short_strangle", "NSE_FO", "NIFTY", EXPIRY, 25500, width=5000)
    assert strikes(edge) == [("S", "PE", 24500, 1), ("S", "CE", 26500, 1)], "beyond the listed strikes the outermost strike is used"
    assert {s["category"] for s in readymade.describe()} == set(readymade.CATEGORIES)
    assert len([s for s in readymade.describe() if s["category"] == "Neutral"]) >= 8
    with pytest.raises(SpecError, match="price has not arrived"):
        readymade.build("short_straddle", "NSE_FO", "NIFTY", EXPIRY, 0)
    with pytest.raises(SpecError, match="Unknown"):
        readymade.build("bogus", "NSE_FO", "NIFTY", EXPIRY, 25500)
    with pytest.raises(SpecError, match="negative"):
        readymade.build("short_strangle", "NSE_FO", "NIFTY", EXPIRY, 25500, width=-10)


def test_every_ready_made_strategy_builds_and_analyses(chain):
    for item in readymade.describe():
        result = readymade.build(item["id"], "NSE_FO", "NIFTY", EXPIRY, 25500)
        priced = [dict(leg("B" if l["action"] == "BUY" else "S", l["type"], l["strike"], max(5.0, 120 - abs(l["strike"] - 25500) * 0.4), l["lots"])) for l in result["legs"]]
        r = analytics.analyse(priced, 25500, NOW)
        assert r["margin"] > 0 and r["pop"] is not None, item["id"]


def test_api_builds_and_analyses(chain, workspace, monkeypatch):
    import app.main as main
    monkeypatch.setattr(main.manager, "clock", lambda: NOW)
    with TestClient(main.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as http:
        listed = http.get("/api/readymade").json()
        assert listed["categories"] == ["Bullish", "Bearish", "Neutral", "Others"]
        built = http.post("/api/readymade/build", json={"template": "short_straddle", "segment": "NSE_FO", "underlying": "NIFTY", "spot": 25508.65, "broker": "upstox"}).json()
        assert [l["key"] for l in built["legs"]] == ["NSE_FO|25500PE", "NSE_FO|25500CE"]
        picks = [{"key": l["key"], "action": l["action"], "lots": l["lots"], "price": p} for l, p in zip(built["legs"], (141.4, 118.2))]
        r = http.post("/api/analyse", json={"legs": picks, "spot": 25508.65, "broker": "upstox"}).json()
        assert round(r["max_profit"]) == 16874 and r["max_loss"] is None and [round(b["price"]) for b in r["breakevens"]] == [25240, 25760]
        bad = http.post("/api/analyse", json={"legs": [{"key": "NSE_FO|1", "action": "SELL", "lots": 1, "price": 1}], "spot": 25500, "broker": "upstox"})
        assert bad.status_code == 422
        none = http.post("/api/readymade/build", json={"template": "short_straddle", "segment": "NSE_FO", "underlying": "BANKNIFTY", "spot": 50000, "broker": "upstox"})
        assert none.status_code == 409

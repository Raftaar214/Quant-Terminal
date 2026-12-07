"""The vectorised algo backtest: same decisions as the live engine on the same candles, pessimistic fills, data loading
and caching. Synthetic prices only."""
from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pytest

from app import algo_backtest as bt
from app import algos, black76
from app.analytics import years_to
from test_algos import BREAK, EXPIRY, Run, at, bar, key, range_candles

DAY = "2026-11-25"
STRIKES = [24500.0 + 50 * i for i in range(41)]


def build_day(spot_candles, future_volume, oi_pe=3_600_000.0, oi_ce=3_000_000.0, fut_candles=None):
    """A day dict as History.load makes it, with Black-76 option candles priced from the spot candles."""
    t = np.array([c["t"] for c in spot_candles])
    m = np.array([int(x[:2]) * 60 + int(x[3:]) for x in t])
    so, sh, sl, sc = (np.array([c[k] for c in spot_candles], dtype=float) for k in "ohlc")
    options = {}
    years = np.array([years_to("NSE_FO", EXPIRY, datetime.fromisoformat(f"{DAY}T{x}:30")) for x in t])
    for k in STRIKES:
        for kind in ("CE", "PE"):
            price = lambda s: np.maximum(black76.price(s, k, years, 0.12, kind == "CE"), 0.6)
            po, pc = price(so), price(sc)
            ph, pl = (price(sh), price(sl)) if kind == "CE" else (price(sl), price(sh))
            options[(k, kind)] = {"o": po, "h": np.maximum.reduce([po, ph, pc]), "l": np.minimum.reduce([po, pl, pc]), "c": pc,
                                  "v": np.full(len(t), 300_000.0), "oi": np.full(len(t), oi_ce if kind == "CE" else oi_pe), "key": key(k, kind)}
    fut = fut_candles or [{"o": c["o"] + 30, "h": c["h"] + 30, "l": c["l"] + 30, "c": c["c"] + 30} for c in spot_candles]
    return {"day": DAY, "expiry": EXPIRY, "segment": "NSE_FO", "t": t, "m": m, "so": so, "sh": sh, "sl": sl, "sc": sc,
            "fo": np.array([c["o"] for c in fut]), "fh": np.array([c["h"] for c in fut]), "fl": np.array([c["l"] for c in fut]), "fc": np.array([c["c"] for c in fut]),
            "fv": np.array(future_volume, dtype=float), "options": options, "strikes": list(STRIKES), "units": 65.0, "step": 50.0}


def candle(hhmm, o, h, l, c):
    return {"t": hhmm, "o": float(o), "h": float(h), "l": float(l), "c": float(c)}


def orb_morning(rally=True):
    spot = range_candles() + [candle(*b) for b in BREAK] + [candle("09:35", 25578, 25579, 25566, 25570), candle("09:36", 25570, 25586, 25569, 25584)]
    level = 25585.0
    for i in range(30):
        hhmm = (at("09:37") + timedelta(minutes=i)).strftime("%H:%M")
        nxt = level + (4.0 if rally else -2.5)
        spot.append(candle(hhmm, level, max(level, nxt) + 1, min(level, nxt) - 1, nxt))
        level = nxt
    volume = [10_000.0] * 15 + [25_000.0] * 5 + [10_000.0] * (len(spot) - 20)
    return spot, volume


def test_vectorised_orb_takes_the_live_engines_trade():
    spot, volume = orb_morning()
    p = algos.validate("orb", {}, "NSE_FO")
    trades, note = bt.orb_day(build_day(spot, volume), p, spread=0.3)
    assert (note["high"], note["low"], note["width"]) == (25560, 25480, 80)
    assert len(trades) == 1
    trade = trades[0]
    assert (trade["side"], trade["strike"], trade["entry_time"], trade["setup"]) == ("CE", 25550.0, "09:37", "retest bounce")
    assert trade["stop_ref"] == pytest.approx(25558) and trade["target_ref"] == pytest.approx(25585 + 2 * 27)
    assert trade["reason"] == "target" and trade["net"] > 0 and trade["trailed"]
    # the live engine on the same candles decides the same entry, strike, stop and target
    live = Run("orb")
    live.chain(at("09:14", 30), 25520.0)
    for i, c in enumerate(spot[:22]):
        bar(live, c["t"], c["o"], c["h"], c["l"], c["c"], volume[i])
    live.chain(at("09:36", 59), 25585.0)
    live.tick(at("09:37", 1), "IDX", 25585.0)
    position = live.state["open"][0]
    assert position["legs"][0]["strike"] == trade["strike"] and position["signal"] == trade["entry_time"]
    assert position["exit_plan"]["stop_ref"] == trade["stop_ref"] and position["exit_plan"]["target_ref"] == trade["target_ref"]


def test_vectorised_orb_stop_is_pessimistic_and_range_filters_apply():
    spot, volume = orb_morning(rally=False)
    p = algos.validate("orb", {}, "NSE_FO")
    trades, _ = bt.orb_day(build_day(spot, volume), p, spread=0.3)
    assert trades and trades[0]["reason"] in ("stop", "premium_stop") and trades[0]["net"] < 0
    wide = algos.validate("orb", {"max_range_pct": 0.2}, "NSE_FO")
    trades, note = bt.orb_day(build_day(spot, volume), wide, spread=0.3)
    assert not trades and "outside" in note["skip"]
    low_pcr = bt.orb_day(build_day(spot, volume, oi_pe=1_000_000.0), p, spread=0.3)
    assert not low_pcr[0] and "PCR" in low_pcr[1]["rejected"][0]


def test_vectorised_orb_with_rupee_exits():
    p = algos.validate("orb", {"exit_mode": "rupees"}, "NSE_FO")
    spot, volume = orb_morning(rally=True)
    win = bt.orb_day(build_day(spot, volume), p, spread=0.3)[0][0]
    assert win["reason"] == "target" and 480 <= win["net"] <= 505, "+₹500 after charges, less the assumed spread on the way out"
    spot, volume = orb_morning(rally=False)
    loss = bt.orb_day(build_day(spot, volume), p, spread=0.3)[0][0]
    assert loss["reason"] == "stop" and -330 <= loss["net"] <= -295


def test_ema_trend_filter_in_the_backtest():
    spot, volume = orb_morning(rally=True)
    with_trend = bt.orb_day(build_day(spot, volume), algos.validate("orb", {"ema_filter": 20}, "NSE_FO"), spread=0.3)[0]
    assert with_trend and with_trend[0]["side"] == "CE", "the breakout closes above the rising EMA 20"
    assert not bt.orb_day(build_day(spot, volume), algos.validate("orb", {"ema_filter": 1}, "NSE_FO"), spread=0.3)[0], \
        "EMA 1 equals the close, so no close is beyond it"


def test_profit_booking_in_the_backtest():
    spot, volume = orb_morning(rally=True)
    trade = bt.orb_day(build_day(spot, volume), algos.validate("orb", {"profit_book": 600}, "NSE_FO"), spread=0.3)[0][0]
    assert trade["reason"] == "profit_book" and 595 <= trade["net"] <= 640
    without = bt.orb_day(build_day(spot, volume), algos.validate("orb", {}, "NSE_FO"), spread=0.3)[0][0]
    assert without["reason"] == "target" and without["net"] > trade["net"], "the full target pays more on a trending day"


def test_profit_lock_in_the_backtest():
    spot, volume = orb_morning(rally=True)
    base = spot[:-30]
    level = 25585.0
    for i in range(30):                                  # up 12 points a minute for 5 minutes, then down 6 a minute
        nxt = level + (12.0 if i < 5 else -6.0)
        base.append(candle((at("09:37") + timedelta(minutes=i)).strftime("%H:%M"), level, max(level, nxt) + 1, min(level, nxt) - 1, nxt))
        level = nxt
    quiet = {"trail_breakeven_r": 0, "target_r": 8, "premium_stop_pct": 0, "daily_loss": 5000}
    p = lambda **k: algos.validate("orb", {**quiet, **k}, "NSE_FO")
    run = lambda **k: bt.orb_day(build_day(base, volume), p(**k), spread=0.3)[0][0]
    off = run()
    even, kept = run(profit_lock_at=1000), run(profit_lock_at=1000, profit_lock_keep=600)
    assert off["reason"] == "stop" and off["net"] < -500
    assert even["reason"] == "profit_lock" and -60 <= even["net"] <= 5
    assert kept["reason"] == "profit_lock" and 540 <= kept["net"] <= 605 and kept["exit_time"] < even["exit_time"]
    assert run(profit_lock_at=9000)["net"] == off["net"], "never reached, so nothing changes"


def test_loss_cap_limits_each_orb_trade():
    spot, volume = orb_morning(rally=False)
    for cap in (300, 500, 700):
        p = algos.validate("orb", {"loss_cap": cap, "premium_stop_pct": 0, "daily_loss": 3000}, "NSE_FO")
        trade = bt.orb_day(build_day(spot, volume), p, spread=0.3)[0][0]
        assert trade["reason"] in ("loss_cap", "stop") and trade["net"] >= -cap - 30, (cap, trade["reason"], trade["net"])
    p = algos.validate("orb", {"loss_cap": 300, "premium_stop_pct": 0, "daily_loss": 3000}, "NSE_FO")
    assert bt.orb_day(build_day(spot, volume), p, spread=0.3)[0][0]["reason"] == "loss_cap"
    spot, volume = orb_morning(rally=True)
    win = bt.orb_day(build_day(spot, volume), algos.validate("orb", {"loss_cap": 700}, "NSE_FO"), spread=0.3)[0][0]
    assert win["reason"] == "target", "a winner that never falls to the cap still reaches its target"


def test_daily_loss_limit_cuts_a_losing_trade_like_the_live_algo():
    spot, volume = orb_morning(rally=False)
    p = algos.validate("orb", {"daily_loss": 300, "premium_stop_pct": 0}, "NSE_FO")
    trade = bt.orb_day(build_day(spot, volume), p, spread=0.3)[0][0]
    assert trade["reason"] == "daily_loss"
    assert -330 <= trade["net"] <= -290, "exits at the limit (charges estimated at the entry price); a gap through it could only make the loss larger"


def test_vectorised_orb_false_breakout_and_weak_volume():
    spot = range_candles() + [candle(*b) for b in BREAK] + [candle(h, *v) for h, v in (("09:35", (25578, 25579, 25556, 25560)), ("09:36", (25560, 25562, 25548, 25550)),
                                                                                       ("09:37", (25550, 25552, 25538, 25540)), ("09:38", (25540, 25542, 25532, 25535)),
                                                                                       ("09:39", (25535, 25537, 25528, 25530)))]
    spot += [candle((at("09:40") + timedelta(minutes=i)).strftime("%H:%M"), 25530, 25532, 25525, 25528) for i in range(20)]
    volume = [10_000.0] * 15 + [25_000.0] * 5 + [10_000.0] * (len(spot) - 20)
    p = algos.validate("orb", {}, "NSE_FO")
    trades, note = bt.orb_day(build_day(spot, volume), p, spread=0.3)
    assert not trades and note["false_breaks"] == ["CE 09:39"]
    reversal = algos.validate("orb", {"trade_false_breakout": True}, "NSE_FO")
    trades, _ = bt.orb_day(build_day(spot, volume), reversal, spread=0.3)
    assert trades and trades[0]["side"] == "PE" and trades[0]["setup"] == "false breakout reversal" and trades[0]["entry_time"] == "09:40"
    weak = [10_000.0] * 15 + [2_000.0] * (len(spot) - 15)
    trades, note = bt.orb_day(build_day(spot, weak), p, spread=0.3)
    assert not trades and "false_breaks" not in note, "a weak break is never confirmed, so it cannot fail either"


def scalper_morning():
    spot, fut = [], []
    for i in range(40):
        hhmm = (at("09:15") + timedelta(minutes=i)).strftime("%H:%M")
        level = 25500.0 + 2 * i
        if i == 21:                                               # 09:36 breaks the last 5-candle high and keeps going
            fut.append(candle(hhmm, level, level + 30, level - 2, level + 28))
        elif i > 21:
            base = 25500 + 2 * 21 + 28 + 6 * (i - 21)
            fut.append(candle(hhmm, base - 6, base + 2, base - 7, base))
        else:
            fut.append(candle(hhmm, level, level + 3, level - 3, level))
        spot.append({k: (v - 20 if k != "t" else v) for k, v in fut[-1].items()})
    return spot, fut


def test_vectorised_scalper_picks_a_delta_strike_and_exits():
    spot, fut = scalper_morning()
    day = build_day(spot, [20_000.0] * len(spot), fut_candles=fut)
    p = algos.validate("scalper", {}, "NSE_FO")
    trades, note = bt.scalper_day(day, p, spread=0.3)
    assert note["signals"] >= 1 and trades, note
    first = trades[0]
    assert first["side"] == "CE" and first["entry_time"] == "09:36" and 0.55 <= first["delta"] <= 0.75
    assert first["lots"] >= 1 and first["stop_points"] > 0 and first["target_points"] > first["stop_points"]
    assert first["reason"] in ("target", "time", "stop")
    assert len(trades) <= 3 and all(t["entry_time"] >= "09:36" for t in trades)
    late = algos.validate("scalper", {"entry_start": "09:50"}, "NSE_FO")
    assert all(t["entry_time"] >= "09:50" for t in bt.scalper_day(day, late, spread=0.3)[0])
    assert not bt.scalper_day(day, p, spread=2.0)[0], "a spread above ₹1 fails every strike"


def test_same_minute_stop_and_target_takes_the_stop():
    spot, fut = scalper_morning()
    day = build_day(spot, [20_000.0] * len(spot), fut_candles=fut)
    p = algos.validate("scalper", {}, "NSE_FO")
    trade = bt.scalper_day(day, p, spread=0.3)[0][0]
    opt = day["options"][(trade["strike"], "CE")]
    i = list(day["t"]).index(trade["entry_time"])
    opt["c"][i] = opt["o"][i]                                     # entry minute ends flat
    opt["h"][i + 1], opt["l"][i + 1] = trade["entry"] + 50, trade["entry"] - trade["stop_points"] - 1   # next minute touches both, not the loss limit
    again = bt.scalper_day(day, p, spread=0.3)[0][0]
    assert again["reason"] == "stop" and again["exit_time"] == day["t"][i + 1]


def test_upstox_tick_size_is_read_in_rupees(workspace, monkeypatch):
    """Upstox gives tick sizes in paise. Read as rupees they made every scalper stop round to 0 and no strike pass."""
    import json

    from app import instrument_file
    rows = [{"segment": "NSE_FO", "instrument_type": "CE", "instrument_key": "NSE_FO|1", "trading_symbol": "NIFTY 25000 CE", "lot_size": 65, "tick_size": 5.0,
             "expiry": 1_796_000_000_000, "strike_price": 25000, "underlying_symbol": "NIFTY", "underlying_key": "NSE_INDEX|Nifty 50", "underlying_type": "INDEX"},
            {"segment": "MCX_FO", "instrument_type": "CE", "instrument_key": "MCX_FO|2", "trading_symbol": "GOLD 159000 CE", "lot_size": 1, "qty_multiplier": 100, "tick_size": 50.0,
             "expiry": 1_796_000_000_000, "strike_price": 159000, "underlying_symbol": "GOLD", "underlying_key": "MCX_FO|9", "underlying_type": "COM"}]
    frame = instrument_file.condense(rows)
    assert frame["tick"].tolist() == [0.05, 0.5]
    # a file saved before the fix (ticks in paise, no unit in its details) is converted when read
    old = frame.assign(tick=frame["tick"] * 100)
    path = instrument_file.cache_dir() / "instruments_upstox_old.parquet"
    old.to_parquet(path, index=False)
    instrument_file._meta_path("upstox").write_text(json.dumps({"file": path.name, "downloaded_at": "2026-11-20T09:00:00", "rows": 2, "broker": "upstox"}), encoding="utf-8")
    instrument_file._cache.pop("upstox", None)
    assert instrument_file._frame("upstox")["tick"].tolist() == [0.05, 0.5]


def test_backtest_api_checks_its_request(workspace, monkeypatch):
    from fastapi.testclient import TestClient

    import app.main as main
    monkeypatch.setattr(main.secure_store, "describe", lambda name: {"id": name, "configured": True})
    monkeypatch.setattr(main.secure_store, "credentials", lambda name: {"access_token": "t"})
    monkeypatch.setattr(main.algo_backtest, "History", lambda *a, **k: "history")
    monkeypatch.setattr(main.algo_backtest, "run", lambda algo, params, history, start, end, spread: {"algo": algo, "start": start, "spread": spread, "lots": params["lots"]})
    body = {"algo": "orb", "segment": "NSE_FO", "underlying": "NIFTY", "params": {"lots": 2}, "date_from": "2026-10-28", "date_to": "2026-11-27"}
    with TestClient(main.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as http:
        assert http.post("/api/algos/backtest", json={**body, "broker": "angelone"}).status_code == 422
        assert http.post("/api/algos/backtest", json={**body, "broker": "upstox", "date_from": "2026-12-01"}).status_code == 422
        assert http.post("/api/algos/backtest", json={**body, "broker": "upstox", "date_from": "2026-01-01"}).status_code == 422
        assert http.post("/api/algos/backtest", json={**body, "broker": "upstox", "params": {"lots": 0}}).status_code == 422
        ok = http.post("/api/algos/backtest", json={**body, "broker": "upstox"})
        assert ok.status_code == 200 and ok.json() == {"algo": "orb", "start": "2026-10-28", "spread": 0.3, "lots": 2}


def test_history_loads_expired_and_active_contracts_and_caches(workspace, monkeypatch):
    calls = []

    def rows(start_hhmm="09:15", n=60, base=25500.0):
        out, stamp = [], datetime.fromisoformat(f"{DAY}T{start_hhmm}:00")
        for i in range(n):
            px = base + i
            out.append([(stamp + timedelta(minutes=i)).isoformat() + "+05:30", px, px + 2, px - 2, px + 1, 6500, 3_000_000])
        return out[::-1]                                          # Upstox sends newest first

    class FakeUpstox:
        def historical_candles(self, k, start, end):
            calls.append(("hist", k))
            return rows()

        def expired_expiries(self, k):
            calls.append(("expiries", k))
            return ["2026-11-20", "2026-11-25"]

        def expired_contracts(self, kind, k, expiry):
            calls.append((kind, expiry))
            if kind == "future":
                return [{"instrument_key": "NSE_FO|F|25-11-2026"}] if expiry == "2026-11-25" else []
            return [{"instrument_key": f"NSE_FO|{int(s)}{t}|25-11-2026", "strike_price": s, "instrument_type": t, "lot_size": 65} for s in STRIKES for t in ("CE", "PE")]

        def expired_candles(self, k, start, end):
            calls.append(("expired", k))
            return rows()

    def contracts(segment, underlying, kind="", expiry="", broker="upstox"):
        if kind == "FUT":
            return {"rows": [{"expiry": "2026-12-29", "key": "NSE_FO|FUTDEC"}], "expiries": ["2026-12-29"], "underlying_key": "NSE_INDEX|Nifty 50"}
        return {"rows": [], "expiries": ["2026-12-01"], "underlying_key": "NSE_INDEX|Nifty 50"}

    monkeypatch.setattr(bt.instrument_file, "contracts", contracts)
    history = bt.History(FakeUpstox(), "upstox", "NSE_FO", "NIFTY", pause=0)
    days = history.load(DAY, DAY, "nearest", 10)
    assert len(days) == 1 and days[0]["expiry"] == "2026-11-25" and days[0]["units"] == 65.0
    assert days[0]["t"][0] == "09:15" and days[0]["sc"][0] == 25501.0, "oldest first after Upstox's newest-first rows"
    assert days[0]["fv"].sum() == 6500 * 60, "volume from the expired November future"
    assert len(days[0]["strikes"]) > 20 and days[0]["options"][(25500.0, "CE")]["oi"][0] == 3_000_000
    first = len(calls)
    history2 = bt.History(FakeUpstox(), "upstox", "NSE_FO", "NIFTY", pause=0)
    history2.load(DAY, DAY, "nearest", 10)
    assert [c for c in calls[first:] if c[0] != "hist"] == [], "expired contracts and their candles come from the cache"
    result = bt.run("orb", algos.validate("orb", {}, "NSE_FO"), history2, DAY, DAY)
    assert result["summary"]["days"] == 1 and result["limits"] and "trades" in result


def test_days_to_expiry_in_the_backtest():
    days = ["2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02"]
    got = bt._dte_map(days, ["2026-11-24", "2026-12-01", "2026-12-08"])
    assert got["2026-11-24"] == ("2026-11-24", 0) and got["2026-11-25"] == ("2026-12-01", 4) and got["2026-11-30"] == ("2026-12-01", 1)
    assert got["2026-12-02"] == ("2026-12-08", 4), "past the loaded days the weekday count is used"
    missing = bt._dte_map(["2026-11-25", "2026-11-26", "2026-11-30", "2026-12-01"], ["2026-12-01"])
    assert missing["2026-11-25"] == ("2026-12-01", 3), "a holiday (27 Nov missing from the data) is not counted"
    p = algos.validate("orb", {"trade_dte": "0,4", "trade_on_expiry_day": True}, "NSE_FO")
    assert bt.skip_reason({"day": "2026-11-25", "expiry": "2026-12-01", "dte": 4}, p) == ""
    assert bt.skip_reason({"day": "2026-11-30", "expiry": "2026-12-01", "dte": 1}, p) == "1 day(s) to expiry"
    off = algos.validate("orb", {"trade_on_expiry_day": False}, "NSE_FO")
    assert bt.skip_reason({"day": "2026-12-01", "expiry": "2026-12-08", "nearest": "2026-12-01", "dte": 0}, off) == "expiry day"

"""Algo paper tests: the option-buying scalper and the opening range breakout, their filters, limits and failure cases.
Every price here is synthetic. No order is ever sent to a broker."""
from __future__ import annotations

import json
import struct
from datetime import datetime, timedelta

import pytest

from app import algos, black76, paper
from app.analytics import years_to
from app.brokers.base import BrokerError
from app.brokers.feeds import decode_angel, decode_upstox
from app.strategy_spec import SpecError

DAY = "2026-11-25"
EXPIRY = "2026-12-01"
STRIKES = [24500.0 + 50 * i for i in range(41)]
UNITS = 65.0
RATES = {"options": {"buy": 0.07, "sell": 0.19}}


def at(hhmm, second=0, day=DAY):
    return datetime.fromisoformat(f"{day}T{hhmm}:{second:02d}")


def key(strike, kind):
    return f"NSE_FO|{int(strike)}{kind}"


def fake_info(expiry=EXPIRY):
    chain = {k: {t: {"key": key(k, t), "label": f"NIFTY {int(k)} {t}", "strike": k, "type": t, "expiry": expiry, "segment": "NSE_FO",
                     "units": UNITS, "tick": 0.05} for t in ("CE", "PE")} for k in STRIKES}
    return {"expiry": expiry, "chain": chain, "strikes": list(STRIKES), "underlying_key": "IDX", "future_key": "FUT", "units": UNITS, "tick": 0.05}


def make_plan(algo, **params):
    return {"name": "test", "tags": ["algo", algo], "algo": algo, "segment": "NSE_FO", "underlying": "NIFTY", "broker": "upstox",
            "params": algos.validate(algo, params, "NSE_FO"), "underlyings": ["NIFTY"], "legs": []}


class Run:
    """Feeds ticks to one algo session, with a fake instrument file and a fake streamed order book."""

    def __init__(self, algo, day=DAY, expiry=EXPIRY, start="09:14", state=None, broker=None, **params):
        self.day, self.expiry = day, expiry
        self.plan = make_plan(algo, **params)
        self.quotes = {}
        self.volume = 1_000_000.0
        self.oi = {}
        self.session = self.attach(algos.AlgoSession(self.plan, RATES, state))
        self.keys = self.session.prepare_day(at(start, day=day), broker)

    def attach(self, session):
        session.book = lambda k: self.quotes.get(k, {})
        session.resolver = lambda plan, today: fake_info(self.expiry)
        return session

    def tick(self, moment, k, price, **fields):
        self.quotes.setdefault(k, {}).update(ltp=price, **fields)
        self.session.on_tick(moment, k, price)
        self.session.advance(moment)

    def chain(self, moment, spot, vol=0.12, spread=0.5, around=12):
        """Price every option near spot with Black-76 and tick it once."""
        years = years_to("NSE_FO", self.expiry, moment)
        for k in STRIKES:
            if abs(k - spot) > around * 50:
                continue
            for t in ("CE", "PE"):
                mid = max(float(black76.price(spot, k, years, vol, t == "CE")), 0.6)
                bid = round(round((mid - spread / 2) / 0.05) * 0.05, 2)
                q = {"bid": bid, "ask": round(bid + spread, 2), "volume": 6_500_000.0, "ask_qty": 1800, "bid_qty": 1800,
                     "oi": self.oi.get(key(k, t), 3_000_000.0 if t == "CE" else 3_600_000.0)}
                self.tick(moment, key(k, t), round(mid, 2), **q)

    @property
    def a(self):
        return self.session.state["algo"]

    @property
    def state(self):
        return self.session.state

    def events(self, kind=None):
        return [e["text"] for e in self.state["events"] if kind is None or e["kind"] == kind]


# ------------------------------------------------------------------------------------------------ scalper
def scalper_market(run, minutes=21, base=25500.0, slope=2.0, start="09:15"):
    """Rising one-minute future candles (EMA 9 above EMA 21, price above VWAP), each 6 points high to low."""
    first = at(start)
    for i in range(minutes):
        level = base + slope * i
        for second, price in ((5, level - 3), (30, level + 3), (55, level)):
            moment = first + timedelta(minutes=i, seconds=second)
            run.volume += 20_000
            run.tick(moment, "FUT", price, volume=run.volume)
            run.tick(moment, "IDX", price - 20)
    return base + slope * (minutes - 1)


def scalper_entry(**params):
    run = Run("scalper", **params)
    last = scalper_market(run)
    run.chain(at("09:36", 0), last - 20)
    high = last + 3
    run.tick(at("09:36", 1), "IDX", high + 1 - 20)
    run.tick(at("09:36", 1), "FUT", high + 1)
    return run


def test_charges_and_stop_target_match_the_worked_example():
    p = algos.validate("scalper", {}, "NSE_FO")
    fee = algos.round_trip(285.85, 285.85, 65, p)
    assert fee == pytest.approx(91.23, abs=0.05)
    # 25500 CE, 1 lot at 285.85, risk 333.33: stop 3.20 and target 9.10 points (the strategy's worked example)
    run = Run("scalper", delta_min=0.01, delta_max=0.99)
    run.a["spot"] = run.a["ref"] = 25700.0
    for k in STRIKES:
        for t in ("CE", "PE"):
            run.quotes[key(k, t)] = {}
    run.quotes[key(25500, "CE")] = {"bid": 285.35, "ask": 285.85, "ltp": 285.6, "volume": 6.5e6, "oi": 3.3e6, "ask_qty": 900}
    scan = run.session._scalper_scan(at("12:49"), "CE")
    row = next(r for r in scan["rows"] if r["strike"] == 25500)
    assert row["lots"] == 1 and row["cost"] == pytest.approx(18580.25)
    assert row["stop_points"] == pytest.approx(3.2) and row["target_points"] == pytest.approx(9.1)
    assert row["score"] == pytest.approx((3.2 - 0.5) / (3.2 + 9.1), abs=1e-3)
    assert row["chosen"] and not row["reason"]


def test_scalper_enters_on_a_breakout_and_shows_every_strike_it_checked():
    run = scalper_entry()
    assert len(run.state["open"]) == 1, run.events()
    position = run.state["open"][0]
    leg, plan = position["legs"][0], position["exit_plan"]
    scan = run.a["scan"]
    assert scan["side"] == "CE" and scan["strikes"] == 21, "ATM and 10 strikes each side are checked"
    chosen = [r for r in scan["rows"] if r["chosen"]]
    assert len(chosen) == 1 and chosen[0]["strike"] == leg["strike"]
    assert all(v is not False for v in chosen[0]["checks"].values())
    assert any(r["checks"].get("delta") is False for r in scan["rows"]), "strikes outside delta 0.55-0.75 are marked as failing"
    assert 0.55 <= chosen[0]["delta"] <= 0.75
    assert leg["entry"] == chosen[0]["ask"] and leg["filled_at"] == "ask" and leg["qty"] == chosen[0]["lots"] * UNITS
    assert plan["stop"] == pytest.approx(leg["entry"] - chosen[0]["stop_points"])
    assert plan["target"] == pytest.approx(leg["entry"] + chosen[0]["target_points"])
    assert position["analysis"]["scan"]["rows"], "the scan is kept with the trade, so it can be shown after it closes"
    assert run.a["machine"] == "OPEN" and run.a["trades"] == 1
    signal = run.a["signal"]
    assert signal["side"] == "CE" and signal["price"] > signal["level"] and signal["ema_fast"] > signal["ema_slow"] and signal["price"] > signal["vwap"]


def test_scalper_target_exit_sells_at_the_bid_and_cools_down():
    run = scalper_entry()
    leg, plan = run.state["open"][0]["legs"][0], run.state["open"][0]["exit_plan"]
    run.tick(at("09:36", 30), leg["key"], plan["target"] + 0.1, bid=plan["target"] - 0.2, ask=plan["target"] + 0.3)
    assert not run.state["open"]
    trade = run.state["closed"][0]
    assert trade["exit_reason"] == "target" and trade["legs"][0]["exit"] == pytest.approx(plan["target"] - 0.2)
    assert trade["net_pnl"] == pytest.approx(trade["gross_pnl"] - trade["costs"])
    assert run.a["machine"] == "COOLDOWN"
    # a fresh breakout during the 5-minute cooldown is ignored
    run.tick(at("09:38", 1), "FUT", 25600.0)
    assert not run.state["open"] and run.a["trades"] == 1
    run.session.advance(at("09:41", 31))
    assert run.a["machine"] == "IDLE"


def test_scalper_stop_and_time_exits():
    run = scalper_entry()
    leg, plan = run.state["open"][0]["legs"][0], run.state["open"][0]["exit_plan"]
    run.tick(at("09:36", 20), leg["key"], plan["stop"] - 0.05, bid=plan["stop"] - 0.3, ask=plan["stop"] + 0.2)
    assert run.state["closed"][-1]["exit_reason"] == "stop"
    run = scalper_entry()
    leg = run.state["open"][0]["legs"][0]
    for second in range(0, 180, 4):                 # quiet market: price inside stop and target, ticks keep coming
        moment = at("09:36", 2) + timedelta(seconds=second)
        run.tick(moment, leg["key"], leg["entry"] + 0.5, bid=leg["entry"] + 0.3, ask=leg["entry"] + 0.8)
    assert run.state["open"], "still inside 3 minutes"
    run.tick(at("09:39", 2), leg["key"], leg["entry"] + 0.5, bid=leg["entry"] + 0.3, ask=leg["entry"] + 0.8)
    assert run.state["closed"][-1]["exit_reason"] == "time"
    assert run.state["closed"][-1]["legs"][0]["exit"] == pytest.approx(leg["entry"] + 0.3)


def test_scalper_takes_one_entry_per_breakout_level():
    run = scalper_entry(cooldown_sec=0)
    leg, plan = run.state["open"][0]["legs"][0], run.state["open"][0]["exit_plan"]
    run.tick(at("09:36", 10), leg["key"], plan["stop"] - 1, bid=plan["stop"] - 1.2, ask=plan["stop"] - 0.7)
    assert not run.state["open"]
    run.tick(at("09:36", 20), "FUT", 25545.0)            # the same 5-candle high is broken again in the same minute
    assert not run.state["open"] and run.a["trades"] == 1


def test_scalper_skips_when_a_quote_is_stale():
    run = Run("scalper")
    last = scalper_market(run)
    run.chain(at("09:35", 50), last - 20)               # options last ticked 11 seconds before the signal
    run.tick(at("09:36", 1), "IDX", last - 16)
    run.tick(at("09:36", 1), "FUT", last + 4)
    assert not run.state["open"]
    assert any("older than 2 s" in t for t in run.events("skip")), run.events()


def test_scalper_no_trade_when_no_strike_passes_and_each_failure_is_marked():
    run = Run("scalper")
    last = scalper_market(run)
    run.chain(at("09:36", 0), last - 20, spread=2.0)    # every spread is above ₹1
    run.tick(at("09:36", 1), "FUT", last + 4)
    assert not run.state["open"]
    scan = run.a["scan"]
    assert scan["passed"] == 0 and scan["result"] == "No strike passed every filter"
    assert all(r["checks"]["spread"] is False for r in scan["rows"])
    assert any("no strike passed" in t for t in run.events("signal"))


def test_scalper_needs_21_candles_and_entry_hours():
    run = Run("scalper")
    last = scalper_market(run, minutes=15)
    run.chain(at("09:30", 0), last - 20)
    run.tick(at("09:30", 1), "FUT", last + 10)
    assert not run.state["open"] and run.a["signal"] is None, "15 candles are not enough for EMA 21"
    run = Run("scalper", entry_start="09:40")
    last = scalper_market(run)
    run.chain(at("09:36", 0), last - 20)
    run.tick(at("09:36", 1), "FUT", last + 4)
    assert not run.state["open"], "before the entry window"


def test_scalper_range_filter_rejects_a_dead_market():
    run = Run("scalper", range_min=20)
    last = scalper_market(run)
    run.chain(at("09:36", 0), last - 20)
    run.tick(at("09:36", 1), "FUT", last + 4)
    assert not run.state["open"], "5-candle range 14 is below 20"


def test_daily_loss_and_risk_left_halt_the_day():
    run = scalper_entry()
    run.session._exit(at("09:37"), run.state["open"][0], "stop")
    run.state["realized_today"] = -850.0                  # risk left 150 is below the 200 minimum
    ok, why = run.session._can_enter(at("10:00"))
    assert not ok and "Risk left" in why and run.a["halted"]
    run = scalper_entry()
    leg, plan = run.state["open"][0]["legs"][0], run.state["open"][0]["exit_plan"]
    run.state["realized_today"] = -950.0
    # LTP is still above the stop, but the loss at the bid plus exit charges takes the day past -1000
    run.tick(at("09:36", 5), leg["key"], plan["stop"] + 1.0, bid=leg["entry"] - 1.0, ask=plan["stop"] + 1.5)
    assert run.state["closed"][-1]["exit_reason"] == "daily_loss"
    assert run.a["machine"] == "HALTED" and run.a["halted"] == "Daily loss limit reached"


def test_max_trades_halts_after_the_third_trade():
    run = scalper_entry(max_trades=1)
    run.session._exit(at("09:37"), run.state["open"][0], "stop")
    assert run.a["machine"] == "HALTED" and "1 trades done" in run.a["halted"]
    ok, _ = run.session._can_enter(at("10:30"))
    assert not ok


def test_feed_loss_keeps_the_position():
    run = scalper_entry()
    leg = run.state["open"][0]["legs"][0]
    run.quotes[leg["key"]]["bid"] = leg["entry"] - 1
    run.session.advance(at("09:36", 4))
    assert run.state["open"], "3 seconds of silence is fine"
    run.session.advance(at("09:36", 7))
    run.session.advance(at("09:36", 8))
    assert run.state["open"] and not run.state["closed"] and len([t for t in run.events("feed") if "kept" in t]) == 2


def test_square_off_time_closes_a_position():
    run = scalper_entry(max_hold_sec=86400, square_off="15:10")
    leg = run.state["open"][0]["legs"][0]
    run.tick(at("15:09", 59), leg["key"], leg["entry"], bid=leg["entry"] - 0.2, ask=leg["entry"] + 0.3)
    assert run.state["open"]
    run.tick(at("15:10", 0), leg["key"], leg["entry"], bid=leg["entry"] - 0.2, ask=leg["entry"] + 0.3)
    assert run.state["closed"][-1]["exit_reason"] == "square_off"


def test_kill_switch_and_stop():
    run = scalper_entry()
    run.session.halt(at("09:36", 3))
    assert run.state["closed"][-1]["exit_reason"] == "kill_switch" and run.a["machine"] == "HALTED"
    assert not run.session._can_enter(at("10:00"))[0]
    run = scalper_entry()
    run.session.stop(at("09:36", 3))
    assert run.state["closed"][-1]["exit_reason"] == "session_stopped"


def test_expiry_day_and_event_days_block_trading():
    run = Run("scalper", day=EXPIRY, expiry=EXPIRY)
    assert run.a["halted"].startswith("Expiry day")
    run = Run("orb", day=EXPIRY, expiry=EXPIRY)
    assert not run.a["halted"], "the ORB trades on expiry day by default"
    run = Run("scalper", event_days="2026-11-25, 2026-12-24")
    assert run.a["halted"].startswith("Event day")


def test_days_to_expiry_filter_and_rolled_expiry_day():
    assert algos.days_to_expiry(DAY, EXPIRY) == 4 and algos.days_to_expiry(EXPIRY, EXPIRY) == 0
    assert algos.days_to_expiry("2026-12-24", "2026-12-29") == 2, "Christmas is not a trading day"
    run = Run("orb", trade_dte="0, 4")
    assert not run.a["halted"] and run.a["dte"] == 4
    run = Run("orb", trade_dte="1,2,3")
    assert run.a["halted"].startswith("4 day(s) to expiry") and run.a["machine"] == "HALTED"
    assert not run.session._can_enter(at("10:00"))[0]
    assert algos.view(run.plan, run.state)["dte"] == 4
    run = Run("orb", day="2026-11-30", trade_dte="1")
    assert not run.a["halted"] and run.a["dte"] == 1
    # nearest_roll trades next week's options on expiry day: "no trades on expiry day" must still see the index's own expiry
    run = Run("orb", day=EXPIRY, expiry="2026-12-08", trade_on_expiry_day=False)
    run.session.resolver = lambda plan, today: {**fake_info("2026-12-08"), "nearest": EXPIRY, "dte": 0}
    run.session.state["algo"] = {}
    run.session.prepare_day(at("09:14", day=EXPIRY))
    assert run.a["halted"].startswith("Expiry day")


def test_state_survives_a_restart_and_a_carried_position_exits_next_day():
    run = scalper_entry()
    saved = json.loads(json.dumps(run.state))
    again = Run("scalper", start="09:40", state=saved)
    assert again.state["open"] and again.a["trades"] == 1 and len(again.a["candles"]) == 21
    assert again.state["open"][0]["legs"][0]["key"] in again.keys, "the open leg keeps streaming after a restart"
    nxt = Run("scalper", day="2026-11-26", start="09:10", state=json.loads(json.dumps(run.state)))
    assert not nxt.state["open"] and nxt.state["closed"][-1]["exit_reason"] == "carried_over"
    assert nxt.a["trades"] == 0 and nxt.a["day"] == "2026-11-26" and DAY in nxt.state["daily"]


def test_chain_follows_the_at_the_money_strike():
    run = Run("scalper")
    run.tick(at("09:15", 1), "IDX", 25500.0)
    first = set(run.session.resubscribe)
    assert key(25500, "CE") in first and key(26100, "PE") in first and key(26200, "CE") not in first
    assert any("Option chain: streaming 25 strikes, calls and puts (52 instruments), around ATM 25500" in t for t in run.events("feed"))
    run.session.resubscribe = None
    run.tick(at("09:16", 1), "IDX", 25540.0)
    assert run.session.resubscribe is None, "one strike of movement keeps the window"
    run.tick(at("09:17", 1), "IDX", 25640.0)
    assert key(26200, "CE") in run.session.resubscribe


def test_live_chain_marks_each_strike_green_or_red():
    run = Run("scalper")
    run.tick(at("09:20", 1), "IDX", 25525.0)
    run.chain(at("09:20", 2), 25525.0)
    chain = run.session.live_chain(at("09:20", 3))
    assert chain["atm"] in (25500.0, 25550.0) and len(chain["rows"]) == 21
    cells = [r["CE"] for r in chain["rows"]]
    assert any(c["ok"] for c in cells) and any(not c["ok"] for c in cells)
    assert all("delta" in c["checks"] for c in cells)


def test_validation_rejects_bad_parameters():
    bad = [({"entry_start": "15:30"}, "before"), ({"delta_min": 0.8, "delta_max": 0.6}, "Delta"), ({"ema_fast": 21, "ema_slow": 9}, "EMA"),
           ({"entry_end": "25:00"}, "HH:MM"), ({"max_trades": 2.5}, "whole"), ({"event_days": "27-11-2026"}, "YYYY-MM-DD"), ({"trade_dte": "1, x"}, "whole number"), ({"trade_dte": "-1"}, "from 0 to 30"),
           ({"capital": "abc"}, "number"), ({"square_off": "14:00"}, "Square off"), ({"signal_source": "x"}, "choose")]
    for change, text in bad:
        with pytest.raises(SpecError, match=text):
            algos.validate("scalper", change, "NSE_FO")
    with pytest.raises(SpecError, match="both"):
        algos.validate("orb", {"range_high": 25600}, "NSE_FO")
    with pytest.raises(SpecError, match="above"):
        algos.validate("orb", {"range_high": 25000, "range_low": 25100}, "NSE_FO")
    with pytest.raises(SpecError, match="Unknown algo"):
        algos.validate("nope", {}, "NSE_FO")
    mcx = algos.validate("orb", {}, "MCX_FO")
    assert mcx["square_off"] == "23:15" and mcx["stt_sell_pct"] == 0.05
    assert {a["id"] for a in algos.describe("NSE_FO")} == {"scalper", "orb", "mother", "rss"}


# ------------------------------------------------------------------------------------------------ ORB
def bar(run, hhmm, o, h, l, c, future_volume=10_000.0):
    for second, price in ((1, o), (15, h), (30, l), (50, c)):
        moment = at(hhmm, second)
        run.tick(moment, "IDX", price)
        if second == 50:
            run.volume += future_volume
            run.tick(moment, "FUT", price + 30, volume=run.volume)


def opening_range(run):
    run.chain(at("09:14", 30), 25520.0)                 # open interest when the day starts
    for i in range(15):
        hhmm = (at("09:15") + timedelta(minutes=i)).strftime("%H:%M")
        h, l = (25560, 25500) if hhmm == "09:20" else (25540, 25480) if hhmm == "09:25" else (25540, 25500)
        bar(run, hhmm, 25520, h, l, 25520)


BREAK = [("09:30", 25540, 25550, 25535, 25548), ("09:31", 25548, 25558, 25545, 25556), ("09:32", 25556, 25570, 25552, 25566),
         ("09:33", 25566, 25578, 25560, 25574), ("09:34", 25574, 25582, 25570, 25578)]


def orb_break(run, volume=25_000.0):
    opening_range(run)
    for hhmm, o, h, l, c in BREAK:
        bar(run, hhmm, o, h, l, c, volume)


def orb_entry(**params):
    run = Run("orb", **params)
    orb_break(run)
    bar(run, "09:35", 25578, 25579, 25566, 25570)       # retest of the 25560 high
    bar(run, "09:36", 25570, 25586, 25569, 25584)       # bounce: closes above the retest candle high
    for k in STRIKES:                                     # puts written near ATM: supports a call entry
        if abs(k - 25585) <= 100:
            run.oi[key(k, "PE")] = 3_900_000.0
    run.chain(at("09:36", 59), 25585.0)                 # options keep ticking up to the candle close
    run.tick(at("09:37", 1), "IDX", 25585.0)
    return run


def test_orb_marks_the_range_and_buys_an_itm_call_after_retest_and_bounce():
    run = orb_entry()
    orb = run.a["orb"]
    assert (orb["high"], orb["low"], orb["width"], orb["valid"]) == (25560, 25480, 80, True)
    side = orb["sides"]["CE"]
    assert side["phase"] == "done" and side["pivot"] == 25566 and all(c["ok"] is not False for c in side["checks"])
    assert len(run.state["open"]) == 1, run.events()
    position = run.state["open"][0]
    leg, plan = position["legs"][0], position["exit_plan"]
    assert leg["strike"] == 25550 and leg["type"] == "CE" and leg["lots"] == 1 and leg["qty"] == UNITS, "ATM 25600, one strike in the money"
    assert plan["stop_ref"] == pytest.approx(25566 - 8) and plan["risk_points"] == pytest.approx(25585 - 25558)
    assert plan["target_ref"] == pytest.approx(25585 + 2 * 27)
    scan = run.a["scan"]
    assert scan["pcr"] == pytest.approx(1.2, abs=0.05) and scan["pe_oi_added"] > scan["ce_oi_added"]
    assert len(scan["rows"]) == 21 and scan["option"]["label"] == "NIFTY 25550 CE"
    assert all(c["ok"] is not False for c in scan["checks"])
    assert position["analysis"]["breakout"], "the breakout checks are kept with the trade"
    # trail to entry after 1R, then target
    run.tick(at("09:40", 1), "IDX", 25613.0)
    assert plan["trailed"] and plan["stop_ref"] == pytest.approx(25585)
    run.quotes[leg["key"]].update(bid=101.0)
    run.tick(at("09:45", 1), "IDX", 25640.0)
    trade = run.state["closed"][-1]
    assert trade["exit_reason"] == "target" and trade["legs"][0]["exit"] == 101.0


def test_rupee_exits_net_500_and_lose_300_after_charges():
    p = algos.validate("orb", {"exit_mode": "rupees"}, "NSE_FO")
    stop, target = algos.rupee_exits(200.0, 65, p)
    assert (stop, target) == (3.4, 8.95), "8.90 would net ₹499.43 once the higher sell price's charges are counted"
    win = (target * 65) - algos.round_trip(200.0, 200.0 + target, 65, p)
    loss = -(stop * 65) - algos.round_trip(200.0, 200.0 - stop, 65, p)
    assert 500 <= win <= 505 and -300 <= loss <= -295
    assert algos.rupee_exits(13.05, 2275, p) == (0.05, 0.3), "35 lots: ₹300 leaves a one-tick stop after about ₹117 of charges"
    assert algos.rupee_exits(13.05, 2275, {**p, "rupee_stop": 100}) is None, "charges larger than the stop"


def test_orb_with_rupee_exits_sells_at_the_rupee_target():
    run = orb_entry(exit_mode="rupees")
    position = run.state["open"][0]
    leg, plan = position["legs"][0], position["exit_plan"]
    assert plan["mode"] == "premium" and plan["target"] > leg["entry"] > plan["stop"]
    assert any("covers the charges" in c["name"] and c["ok"] for c in run.a["scan"]["checks"])
    run.tick(at("09:38", 1), leg["key"], plan["target"], bid=plan["target"], ask=plan["target"] + 0.3)
    trade = run.state["closed"][-1]
    assert trade["exit_reason"] == "target" and 500 <= trade["net_pnl"] <= 505
    run = orb_entry(exit_mode="rupees")
    leg, plan = run.state["open"][0]["legs"][0], run.state["open"][0]["exit_plan"]
    run.tick(at("09:38", 1), "IDX", 25540.0)                     # the underlying stop does not apply in rupee mode
    assert run.state["open"]
    run.tick(at("09:38", 2), leg["key"], plan["stop"], bid=plan["stop"], ask=plan["stop"] + 0.3)
    assert run.state["closed"][-1]["exit_reason"] == "stop" and -300 <= run.state["closed"][-1]["net_pnl"] <= -295


def test_orb_loss_cap_exits_a_trade_at_its_rupee_limit():
    run = orb_entry(loss_cap=500)
    position = run.state["open"][0]
    leg, plan = position["legs"][0], position["exit_plan"]
    assert plan["mode"] == "underlying" and plan["loss_cap_price"] < leg["entry"]
    assert any("loss cap covers the charges" in c["name"] and c["ok"] for c in run.a["scan"]["checks"])
    run.tick(at("09:38", 1), leg["key"], plan["loss_cap_price"], bid=plan["loss_cap_price"], ask=plan["loss_cap_price"] + 0.3)
    trade = run.state["closed"][-1]
    assert trade["exit_reason"] == "loss_cap" and -500 <= trade["net_pnl"] <= -480
    assert orb_entry().state["open"][0]["exit_plan"]["loss_cap_price"] is None, "off by default"


def test_orb_ema_trend_filter():
    run = orb_entry(ema_filter=20)
    check = next(c for c in run.a["orb"]["sides"]["CE"]["checks"] if c["name"] == "EMA 20 side")
    assert check["ok"] and run.state["open"]
    blocked = Run("orb", ema_filter=1)
    orb_break(blocked)
    blocked.tick(at("09:35", 1), "IDX", 25578.0)
    side = blocked.a["orb"]["sides"]["CE"]
    assert side["phase"] == "watch" and any(c["name"] == "EMA 1 side" and c["ok"] is False for c in side["checks"])


def test_profit_booking_sells_at_rupee_profit_after_charges():
    p = algos.validate("orb", {"profit_book": 600}, "NSE_FO")
    points = algos.profit_points(200.0, 65, 600, p)
    net = points * 65 - algos.round_trip(200.0, 200.0 + points, 65, p)
    assert 600 <= net <= 605
    run = orb_entry(profit_book=600)
    leg, plan = run.state["open"][0]["legs"][0], run.state["open"][0]["exit_plan"]
    assert plan["profit_price"] == pytest.approx(leg["entry"] + algos.profit_points(leg["entry"], leg["qty"], 600, run.session.p))
    run.tick(at("09:38", 1), leg["key"], plan["profit_price"] + 0.2, bid=plan["profit_price"] - 0.05, ask=plan["profit_price"] + 0.3)
    assert run.state["open"], "the bid is still below the profit price"
    run.tick(at("09:38", 2), leg["key"], plan["profit_price"] + 0.3, bid=plan["profit_price"], ask=plan["profit_price"] + 0.4)
    trade = run.state["closed"][-1]
    assert trade["exit_reason"] == "profit_book" and 600 <= trade["net_pnl"] <= 605


def lock_tick(run, when, leg, price):
    run.tick(when, leg["key"], price + 0.1, bid=price, ask=price + 0.2)


def test_profit_lock_sells_when_the_profit_falls_back():
    run = orb_entry(profit_lock_at=1000, profit_lock_keep=400, trail_breakeven_r=0)
    leg, plan = run.state["open"][0]["legs"][0], run.state["open"][0]["exit_plan"]
    assert plan["lock_arm_price"] > plan["lock_price"] > leg["entry"] and plan["locked"] is False
    lock_tick(run, at("09:38", 1), leg, plan["lock_price"])
    assert run.state["open"], "not armed yet, so the lock price does nothing"
    lock_tick(run, at("09:38", 2), leg, plan["lock_arm_price"] - 0.05)
    assert plan["locked"] is False, "the bid has to reach the trigger"
    lock_tick(run, at("09:38", 3), leg, plan["lock_arm_price"])
    assert plan["locked"] is True and run.state["open"] and any("400" in t for t in run.events("lock"))
    lock_tick(run, at("09:38", 4), leg, plan["lock_price"] + 0.05)
    assert run.state["open"], "still above the locked profit"
    lock_tick(run, at("09:38", 5), leg, plan["lock_price"])
    trade = run.state["closed"][-1]
    assert trade["exit_reason"] == "profit_lock" and 400 <= trade["net_pnl"] <= 405


def test_profit_lock_at_breakeven_and_off():
    run = orb_entry(profit_lock_at=1000, trail_breakeven_r=0)
    leg, plan = run.state["open"][0]["legs"][0], run.state["open"][0]["exit_plan"]
    lock_tick(run, at("09:38", 1), leg, plan["lock_arm_price"] + 1)
    lock_tick(run, at("09:38", 2), leg, plan["lock_price"])
    trade = run.state["closed"][-1]
    assert trade["exit_reason"] == "profit_lock" and 0 <= trade["net_pnl"] <= 5, "breakeven covers both orders' charges"
    off = orb_entry()
    leg, plan = off.state["open"][0]["legs"][0], off.state["open"][0]["exit_plan"]
    assert plan["lock_arm_price"] is None and plan["lock_price"] is None
    with pytest.raises(SpecError, match="below"):
        algos.validate("orb", {"profit_lock_at": 1000, "profit_lock_keep": 1000}, "NSE_FO")
    algos.validate("orb", {"profit_lock_at": 0, "profit_lock_keep": 0}, "NSE_FO")


def test_profit_lock_change_on_a_running_test_and_old_positions():
    run = orb_entry()
    leg, plan = run.state["open"][0]["legs"][0], run.state["open"][0]["exit_plan"]
    for k in ("lock_arm_price", "lock_price", "locked"):
        plan.pop(k)                                      # a position saved before this setting existed
    lock_tick(run, at("09:38", 1), leg, leg["entry"] + 5)
    assert run.state["open"]
    run.session.update_params({"profit_lock_at": 1000, "profit_lock_keep": 300}, at("09:40"))
    assert plan["lock_arm_price"] > plan["lock_price"] > leg["entry"]
    lock_tick(run, at("09:40", 2), leg, plan["lock_arm_price"])
    assert plan["locked"]
    run.session.update_params({"profit_lock_at": 0, "profit_lock_keep": 0}, at("09:41"))
    assert plan["lock_price"] is None and plan["locked"] is False
    lock_tick(run, at("09:41", 2), leg, leg["entry"])
    assert run.state["open"], "switched off"


def test_square_off_closes_the_position_and_keeps_trading():
    run = orb_entry()
    assert run.session.square_off(at("09:40"))
    assert run.state["closed"][-1]["exit_reason"] == "manual_square_off"
    assert run.a["machine"] == "IDLE" and not run.a["halted"]
    ok, why = run.session._can_enter(at("09:45"))
    assert ok, why
    assert not run.session.square_off(at("09:46")), "nothing left to square off"


def test_exit_settings_change_on_a_running_test():
    run = orb_entry()
    leg, plan = run.state["open"][0]["legs"][0], run.state["open"][0]["exit_plan"]
    assert plan["profit_price"] is None
    run.session.update_params({"profit_book": 600, "loss_cap": 500}, at("09:40"))
    assert plan["profit_price"] > leg["entry"] > plan["loss_cap_price"], "the open position is re-priced at once"
    assert run.plan["params"]["profit_book"] == 600 and any("profit_book 0.0 → 600.0" in t for t in run.events("settings"))
    with pytest.raises(SpecError, match="cannot be changed"):
        run.session.update_params({"range_minutes": 30}, at("09:41"))
    with pytest.raises(SpecError):
        run.session.update_params({"daily_loss": -5}, at("09:41"))
    halted = orb_entry(daily_loss=300)
    halted.tick(at("09:38", 1), halted.state["open"][0]["legs"][0]["key"], 160.0, bid=150.0, ask=160.5)
    assert halted.a["halted"].startswith("Daily loss")
    halted.session.update_params({"daily_loss": 3000}, at("09:39"))
    assert not halted.a["halted"] and halted.a["machine"] == "IDLE", "a higher limit lets the day trade again"


def test_orb_stop_and_premium_stop():
    run = orb_entry()
    run.tick(at("09:38", 1), "IDX", 25557.0)
    assert run.state["closed"][-1]["exit_reason"] == "stop"
    run = orb_entry(premium_stop_pct=10)
    leg = run.state["open"][0]["legs"][0]
    run.tick(at("09:38", 1), leg["key"], leg["entry"] * 0.85, bid=leg["entry"] * 0.84, ask=leg["entry"] * 0.86)
    assert run.state["closed"][-1]["exit_reason"] == "premium_stop"


def test_orb_false_breakout_is_not_traded():
    run = Run("orb")
    orb_break(run)
    for hhmm, o, h, l, c in [("09:35", 25578, 25579, 25556, 25560), ("09:36", 25560, 25562, 25548, 25550), ("09:37", 25550, 25552, 25538, 25540),
                             ("09:38", 25540, 25542, 25532, 25535), ("09:39", 25535, 25537, 25528, 25530)]:
        bar(run, hhmm, o, h, l, c)
    run.tick(at("09:40", 1), "IDX", 25530.0)
    assert not run.state["open"] and not run.state["closed"]
    orb = run.a["orb"]
    assert len(orb["false_breaks"]) == 1 and orb["false_breaks"][0]["side"] == "CE" and orb["sides"]["CE"]["phase"] == "watch"
    assert any("false breakout" in t for t in run.events("orb"))


def test_orb_false_breakout_reversal_buys_a_put_when_enabled():
    run = Run("orb", trade_false_breakout=True)
    orb_break(run)
    for hhmm, o, h, l, c in [("09:35", 25578, 25579, 25556, 25560), ("09:36", 25560, 25562, 25548, 25550), ("09:37", 25550, 25552, 25538, 25540),
                             ("09:38", 25540, 25542, 25532, 25535), ("09:39", 25535, 25537, 25528, 25530)]:
        bar(run, hhmm, o, h, l, c)
    run.chain(at("09:39", 59), 25530.0)
    run.tick(at("09:40", 1), "IDX", 25530.0)
    assert len(run.state["open"]) == 1, run.events()
    leg, plan = run.state["open"][0]["legs"][0], run.state["open"][0]["exit_plan"]
    assert leg["type"] == "PE" and leg["strike"] == 25600, "ATM 25550, one strike in the money for a put"
    assert plan["dir"] == -1 and plan["stop_ref"] == pytest.approx(25582 + 8), "stop above the failed break's high"


def test_orb_weak_breakout_with_low_volume_is_not_confirmed():
    run = Run("orb")
    orb_break(run, volume=2_000.0)
    run.tick(at("09:35", 1), "IDX", 25578.0)            # closes the 09:30-09:34 breakout candle
    side = run.a["orb"]["sides"]["CE"]
    assert side["phase"] == "watch" and side["weak"] == 1
    assert any(c["ok"] is False and "Volume" in c["name"] for c in side["checks"])
    assert any("weak close" in t for t in run.events("orb"))


def test_orb_without_volume_data_still_works_and_says_so():
    run = Run("orb")
    run.chain(at("09:14", 30), 25520.0)
    for i in range(15):
        hhmm = (at("09:15") + timedelta(minutes=i)).strftime("%H:%M")
        for second, price in ((1, 25520), (15, 25560 if hhmm == "09:20" else 25540), (30, 25480 if hhmm == "09:25" else 25500), (50, 25520)):
            run.tick(at(hhmm, second), "IDX", price)
    for hhmm, o, h, l, c in BREAK:
        for second, price in ((1, o), (15, h), (30, l), (50, c)):
            run.tick(at(hhmm, second), "IDX", price)
    run.tick(at("09:35", 1), "IDX", 25578)
    side = run.a["orb"]["sides"]["CE"]
    assert side["phase"] == "broken"
    assert any(c["value"] == "no volume data" for c in side["checks"])


def test_orb_started_after_the_range_needs_a_range_by_hand():
    run = Run("orb", start="10:00")
    run.tick(at("10:00", 1), "IDX", 25600.0)
    orb = run.a["orb"]
    assert orb["ready"] and orb["valid"] is False and "not recorded" in orb["why"]
    run = Run("orb", start="10:00", range_high=25560, range_low=25480)
    run.tick(at("10:00", 1), "IDX", 25540.0)
    assert run.a["orb"]["valid"] and run.a["orb"]["high"] == 25560


def test_orb_skips_a_range_that_is_too_wide():
    run = Run("orb", start="10:00", range_high=26000, range_low=25000)
    run.tick(at("10:00", 1), "IDX", 25540.0)
    assert run.a["orb"]["valid"] is False and "wider" in run.a["orb"]["why"]


def test_orb_drops_the_setup_when_no_retest_comes():
    run = Run("orb", retest_timeout_min=5)
    orb_break(run)
    for i in range(7):
        hhmm = (at("09:35") + timedelta(minutes=i)).strftime("%H:%M")
        bar(run, hhmm, 25640, 25650, 25635, 25645)          # price runs away and never returns to 25560
    assert run.a["orb"]["sides"]["CE"]["phase"] == "missed" and not run.state["open"]
    assert any("no retest" in t for t in run.events("orb"))


def test_orb_low_pcr_blocks_a_call_and_shows_why():
    run = Run("orb")
    for k in STRIKES:
        run.oi[key(k, "PE")] = 1_200_000.0                   # PCR 0.4
    orb_break(run)
    bar(run, "09:35", 25578, 25579, 25566, 25570)
    bar(run, "09:36", 25570, 25586, 25569, 25584)
    run.chain(at("09:36", 59), 25585.0)
    run.tick(at("09:37", 1), "IDX", 25585.0)
    assert not run.state["open"]
    scan = run.a["scan"]
    assert any(c["ok"] is False and c["name"].startswith("PCR") for c in scan["checks"])
    assert scan["result"].startswith("Not taken")
    assert run.a["orb"]["sides"]["CE"]["phase"] == "missed"


def test_orb_without_retest_enters_on_the_confirmed_break():
    run = Run("orb", require_retest=False)
    orb_break(run)
    run.chain(at("09:34", 59), 25578.0)
    run.tick(at("09:35", 1), "IDX", 25578.0)
    assert len(run.state["open"]) == 1 and run.state["open"][0]["analysis"]["setup"]["kind"] == "breakout"


def test_orb_one_trade_per_side():
    run = orb_entry()
    run.tick(at("09:38", 1), "IDX", 25557.0)                 # stopped out
    assert run.state["closed"]
    ok = run.session._orb_entry("CE", at("10:30"), {"kind": "retest bounce", "level": 25560, "pivot": 25566, "trigger": 25579, "candle": "10:29"})
    assert not ok and any("already taken" in t for t in run.events("skip"))


# ------------------------------------------------------------------------------------------------ started late: broker candles
class CandleBroker:
    label = "Fake broker"

    def __init__(self, data=None, error=None):
        self.data, self.error, self.calls = data or {}, error, []

    def intraday_candles(self, key, day):
        self.calls.append((key, day))
        if self.error:
            raise BrokerError(self.error)
        return self.data.get(key, [])


def candle(hhmm, o, h, l, c, v=0.0):
    return {"t": hhmm, "o": float(o), "h": float(h), "l": float(l), "c": float(c), "v": float(v)}


def range_candles():
    out = []
    for i in range(15):
        hhmm = (at("09:15") + timedelta(minutes=i)).strftime("%H:%M")
        h, l = (25560, 25500) if hhmm == "09:20" else (25540, 25480) if hhmm == "09:25" else (25540, 25500)
        out.append(candle(hhmm, 25520, h, l, 25520))
    return out


def future_volume(candles, per_minute=10_000.0):
    return [{**c, "o": c["o"] + 30, "h": c["h"] + 30, "l": c["l"] + 30, "c": c["c"] + 30, "v": per_minute} for c in candles]


def test_orb_started_late_loads_the_opening_range_from_broker_candles():
    spot = range_candles() + [candle(*BREAK[0][:1], *BREAK[0][1:])]
    broker = CandleBroker({"IDX": spot, "FUT": future_volume(range_candles()) + future_volume([spot[-1]], 25_000.0)})
    run = Run("orb", start="09:31", broker=broker)
    assert broker.calls == [("IDX", DAY), ("FUT", DAY)], "levels from the spot, volume from the future"
    orb = run.a["orb"]
    assert (orb["high"], orb["low"], orb["n"], orb["valid"]) == (25560, 25480, 15, True)
    assert orb["vol"] == 150_000.0
    assert run.a["backfill"] == {"at": f"{DAY}T09:31:00", "count": 16, "first": "09:15", "last": "09:30"}
    assert any("Loaded 16 one-minute candles 09:15-09:30" in t for t in run.events("backfill"))
    # the breakout candle 09:30-09:34 continues from the loaded 09:30 minute with live ticks, then retest, bounce and entry
    run.chain(at("09:31", 0), 25550.0)
    for hhmm, o, h, l, c in BREAK[1:]:
        bar(run, hhmm, o, h, l, c, 25_000.0)
    bar(run, "09:35", 25578, 25579, 25566, 25570)
    bar(run, "09:36", 25570, 25586, 25569, 25584)
    run.chain(at("09:36", 59), 25585.0)
    run.tick(at("09:37", 1), "IDX", 25585.0)
    assert len(run.state["open"]) == 1 and run.state["open"][0]["legs"][0]["label"] == "NIFTY 25550 CE", run.events()


def test_orb_setup_that_completed_before_the_start_is_not_traded():
    spot = range_candles() + [candle(*b) for b in BREAK] + [candle("09:35", 25578, 25579, 25566, 25570), candle("09:36", 25570, 25586, 25569, 25584)]
    broker = CandleBroker({"IDX": spot, "FUT": future_volume(range_candles()) + future_volume([candle(*b) for b in BREAK], 25_000.0)})
    run = Run("orb", start="09:38", broker=broker)
    side = run.a["orb"]["sides"]["CE"]
    assert run.a["orb"]["valid"] and side["phase"] == "missed" and not run.state["open"]
    assert any("before the test was running" in t for t in run.events("skip"))
    assert any("breakout above 25560.00 confirmed" in t for t in run.events("orb")), "the earlier break is still found and logged"


def late_break_market():
    """A busy open (100,000 a minute), a quiet morning inside the range (5,000), then a 10:15 breakout on 8,000 a minute."""
    spot, fut = range_candles(), []
    for c in spot:
        fut.append({**c, "v": 100_000.0})
    for i in range(45):
        hhmm = (at("09:30") + timedelta(minutes=i)).strftime("%H:%M")
        spot.append(candle(hhmm, 25520, 25540, 25500, 25520))
        fut.append(candle(hhmm, 25550, 25570, 25530, 25550, 5_000))
    for i, (o, h, l, c) in enumerate([(25545, 25555, 25540, 25552), (25552, 25560, 25548, 25558), (25558, 25570, 25555, 25566),
                                      (25566, 25576, 25562, 25574), (25574, 25580, 25570, 25578)]):
        hhmm = (at("10:15") + timedelta(minutes=i)).strftime("%H:%M")
        spot.append(candle(hhmm, o, h, l, c))
        fut.append(candle(hhmm, o + 30, h + 30, l + 30, c + 30, 8_000))
    return CandleBroker({"IDX": spot, "FUT": fut})


def test_breakout_volume_is_compared_with_the_last_20_minutes():
    run = Run("orb", start="10:20", broker=late_break_market())
    side = run.a["orb"]["sides"]["CE"]
    volume = next(c for c in side["checks"] if c["name"].startswith("Volume"))
    assert side["phase"] in ("broken", "missed") and volume["ok"] and volume["value"] == "1.60×"
    assert "last 20 minutes" in volume["name"]
    old = Run("orb", start="10:20", broker=late_break_market(), volume_baseline="range")
    volume = next(c for c in old.a["orb"]["sides"]["CE"]["checks"] if c["name"].startswith("Volume"))
    assert old.a["orb"]["sides"]["CE"]["phase"] == "watch" and volume["ok"] is False and volume["value"] == "0.08×"


def test_activity_is_listed_newest_first_by_event_time():
    run = Run("orb", start="10:20", broker=late_break_market())
    row = {"id": 1, "name": "t", "broker": "upstox", "status": "running", "message": "", "created_at": "", "updated_at": "",
           "params_json": json.dumps({"strategy": run.plan, "symbols": ["NIFTY"], "kind": "algo"}), "state_json": json.dumps(run.state)}
    stamps = [e["ts"] for e in paper._public(row, True)["events"]]
    assert stamps == sorted(stamps, reverse=True) and stamps[-1] < f"{DAY}T10:20:00" <= stamps[0]


def test_scalper_started_late_has_its_candles_at_once():
    futs = []
    for i in range(50):
        level = 25500.0 + 2 * i
        futs.append(candle((at("09:15") + timedelta(minutes=i)).strftime("%H:%M"), level, level + 3, level - 3, level, 20_000))
    broker = CandleBroker({"FUT": futs})
    run = Run("scalper", start="10:05", broker=broker)
    assert broker.calls == [("FUT", DAY)], "the future is both the signal and the volume"
    ind = run.a["ind"]
    assert ind["completed"] == 50 and ind["ema_fast"] > ind["ema_slow"] and run.a["vol"] == 1_000_000.0
    last = futs[-1]["c"]
    run.tick(at("10:05", 1), "IDX", last - 20)
    run.chain(at("10:05", 2), last - 20)
    run.tick(at("10:05", 3), "FUT", last + 4)
    assert len(run.state["open"]) == 1, "no 21-minute wait after a late start"


def test_failed_candle_download_is_logged_and_live_ticks_still_work():
    run = Run("orb", start="10:00", broker=CandleBroker(error="Upstox error: no data"))
    assert any("could not be loaded" in t and "no data" in t for t in run.events("backfill"))
    run.tick(at("10:00", 1), "IDX", 25600.0)
    assert run.a["orb"]["valid"] is False and "could not be loaded" in run.a["orb"]["why"]
    run = Run("orb", start="10:00", broker=CandleBroker({}))
    assert any("returned no one-minute candles" in t for t in run.events("backfill"))
    run = Run("orb", start="09:10", broker=(early := CandleBroker({})))
    assert early.calls == [], "before the market opens there is nothing to load"


def test_restart_fills_missed_minutes_without_replaying_a_built_range():
    run = orb_entry()
    saved = json.loads(json.dumps(run.state))
    gap = [candle(f"09:{m}", 25590, 25595, 25585, 25592) for m in range(37, 45)]
    again = Run("orb", start="09:45", state=saved, broker=CandleBroker({"IDX": gap, "FUT": future_volume(gap)}))
    assert again.a["orb"]["sides"]["CE"]["phase"] == "done" and again.state["open"], "a range already built is kept as it was"
    assert [c["t"] for c in again.a["candles"]][-8:] == [f"09:{m}" for m in range(37, 45)]


def test_candle_rows_from_both_brokers_are_read():
    from app.brokers.base import parse_candles
    upstox = [["2026-11-25T09:17:00+05:30", 25510, 25520, 25505, 25515, 1200, 0], ["2026-11-25T09:16:00+05:30", 25500, 25512, 25498, 25510, 900, 0],
              ["2026-11-24T15:29:00+05:30", 1, 1, 1, 1, 1, 0], ["bad"], ["2026-11-25T03:45:00Z", 25490, 25501, 25489, 25500, 800]]
    assert [c["t"] for c in parse_candles(upstox, DAY)] == ["09:15", "09:16", "09:17"], "oldest first, UTC converted to IST, other days dropped"
    assert parse_candles(upstox, DAY)[2] == {"t": "09:17", "o": 25510.0, "h": 25520.0, "l": 25505.0, "c": 25515.0, "v": 1200.0}
    angel = [["2026-11-25T09:15:00+05:30", 25500.0, 25510.0, 25490.0, 25505.0, 0]]
    assert parse_candles(angel, DAY)[0]["v"] == 0.0


def test_upstox_and_angel_candle_requests(monkeypatch):
    import httpx

    from app.brokers.angelone import AngelOneBroker
    from app.brokers.upstox import UpstoxBroker
    seen = []

    def upstox(request):
        seen.append(request.url.raw_path.decode())
        if "/v3/" in request.url.path:
            return httpx.Response(400, json={"status": "error", "errors": [{"message": "use v2"}]})
        return httpx.Response(200, json={"status": "success", "data": {"candles": [["2026-11-25T09:15:00+05:30", 25500, 25510, 25490, 25505, 0, 0]]}})

    rows = UpstoxBroker({"access_token": "t"}, transport=httpx.MockTransport(upstox)).intraday_candles("NSE_INDEX|Nifty 50", DAY)
    assert rows[0]["t"] == "09:15" and rows[0]["c"] == 25505.0
    assert seen == ["/v3/historical-candle/intraday/NSE_INDEX%7CNifty%2050/minutes/1", "/v2/historical-candle/intraday/NSE_INDEX%7CNifty%2050/1minute"]

    sent = []

    def angel(request):
        if request.url.path.endswith("loginByPassword"):
            return httpx.Response(200, json={"status": True, "data": {"jwtToken": "jwt", "feedToken": "f"}})
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"status": True, "data": [["2026-11-25T09:15:00+05:30", 25500, 25510, 25490, 25505, 0]]})

    creds = {"api_key": "k", "client_id": "c", "pin": "1", "totp_secret": "JBSWY3DPEHPK3PXP"}
    rows = AngelOneBroker(creds, transport=httpx.MockTransport(angel)).intraday_candles("1|99926000", DAY)
    assert rows[0]["o"] == 25500.0
    assert sent[0]["exchange"] == "NSE" and sent[0]["symboltoken"] == "99926000" and sent[0]["interval"] == "ONE_MINUTE" and sent[0]["fromdate"] == f"{DAY} 09:00"
    with pytest.raises(BrokerError):
        AngelOneBroker(creds, transport=httpx.MockTransport(angel)).intraday_candles("NIFTY", DAY)


# ------------------------------------------------------------------------------------------------ feed extras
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


def test_feeds_carry_volume_open_interest_and_depth_quantity():
    ltpc = varint(1 << 3 | 1) + struct.pack("<d", 219.3)
    quote = varint(1 << 3) + varint(650) + varint(2 << 3 | 1) + struct.pack("<d", 219.05) + varint(3 << 3) + varint(130) + varint(4 << 3 | 1) + struct.pack("<d", 219.45)
    market_ff = field(1, ltpc) + field(2, field(1, quote)) + varint(6 << 3) + varint(123456) + varint(7 << 3 | 1) + struct.pack("<d", 98765.0)
    frame = varint(1 << 3) + varint(1) + field(2, field(1, b"NSE_FO|1") + field(2, field(2, field(1, market_ff))))
    (tick,) = decode_upstox(frame)
    assert tick[:4] == ("NSE_FO|1", 219.3, 219.05, 219.45)
    assert tick[4] == {"bid_qty": 650, "ask_qty": 130, "volume": 123456.0, "oi": 98765.0}
    v2 = varint(1 << 3) + varint(650) + varint(2 << 3 | 1) + struct.pack("<d", 219.0) + varint(3 << 3) + varint(4) + varint(4 << 3) + varint(130) + varint(5 << 3 | 1) + struct.pack("<d", 219.5)
    frame = varint(1 << 3) + varint(1) + field(2, field(1, b"NSE_FO|2") + field(2, field(2, field(1, field(1, ltpc) + field(2, field(1, v2))))))
    assert decode_upstox(frame)[0][4] == {"bid_qty": 650, "ask_qty": 130}, "v2 layout: ask quantity is field 4, field 3 is the order count"
    body = bytearray(379)
    struct.pack_into("<BB25sqqq", body, 0, 3, 2, b"45450", 7, 1, 21930)
    struct.pack_into("<q", body, 67, 5_000_000)
    struct.pack_into("<q", body, 131, 2_500_000)
    struct.pack_into("<hqqh", body, 147, 1, 650, 21905, 3)
    struct.pack_into("<hqqh", body, 147 + 5 * 20, 0, 975, 21945, 2)
    (tick,) = decode_angel(bytes(body))
    assert tick[:4] == ("2|45450", 219.3, 219.05, 219.45)
    assert tick[4] == {"volume": 5_000_000.0, "oi": 2_500_000.0, "bid_qty": 650, "ask_qty": 975}


# ------------------------------------------------------------------------------------------------ runner and API
def test_runner_streams_the_chain_halts_and_shows_the_algo(workspace, monkeypatch):
    from test_feed_subscriptions import Broker
    monkeypatch.setattr(algos, "resolve_day", lambda plan, today: fake_info())
    broker = Broker()
    clock = {"now": at("09:20")}
    manager = paper.ForwardManager(broker_factory=lambda name: broker, clock=lambda: clock["now"])
    plan = make_plan("scalper")
    session_id = manager.create(plan["name"], "upstox", plan, ["NIFTY"], RATES, None, kind="algo")
    manager.pump()
    assert broker.feed.keys == {"IDX", "FUT"}, "no price yet: only the underlying and the future"
    broker.feed.on_ticks([("IDX", 25525.0, None, None, {}), ("FUT", 25545.0, 25544.9, 25545.2, {"volume": 1e6, "oi": 9e6})])
    manager.pump()
    manager.pump()
    assert key(25500, "CE") in broker.feed.keys and key(26050, "PE") in broker.feed.keys and len(broker.feed.keys) == 2 + 2 * 25
    assert manager._quotes[("upstox", "FUT")]["oi"] == 9e6, "volume and OI from the feed are kept with the quote"
    session = manager._sessions[session_id][0]
    assert session.book("FUT")["volume"] == 1e6
    view = paper.get_session(session_id, manager)
    assert view["kind"] == "algo" and view["algo"]["label"] == "Option buying scalper" and view["algo_name"]
    chain = manager.algo_live(session_id)
    assert chain["atm"] in (25500.0, 25550.0) and chain["rows"]
    assert manager.halt_session(session_id)
    assert paper.get_session(session_id, manager)["algo"]["machine"] == "HALTED"
    assert manager.stop_session(session_id)
    assert broker.feed.keys == set()


def test_api_creates_validates_and_halts_an_algo_test(workspace, monkeypatch):
    from fastapi.testclient import TestClient

    import app.main as main
    from test_feed_subscriptions import Broker
    monkeypatch.setattr(algos, "resolve_day", lambda plan, today: fake_info())
    monkeypatch.setattr(algos.instrument_file, "contracts", lambda *a, **k: {"rows": [], "expiries": [EXPIRY]})
    broker = Broker()
    manager = paper.ForwardManager(broker_factory=lambda name: broker, clock=lambda: at("09:20"))
    monkeypatch.setattr(main, "manager", manager)
    monkeypatch.setattr(main.secure_store, "describe", lambda name: {"id": name, "configured": True})
    with TestClient(main.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as http:
        listed = http.get("/api/algos?segment=MCX_FO").json()
        assert {a["id"] for a in listed} == {"scalper", "orb", "mother", "rss"}
        assert next(p for p in listed[1]["params"] if p["key"] == "square_off")["default"] == "23:15"
        bad = http.post("/api/forward/algo", json={"algo": "scalper", "segment": "NSE_FO", "underlying": "NIFTY", "params": {"delta_min": 0.9}, "broker": "upstox"})
        assert bad.status_code == 422 and "Delta" in bad.json()["detail"]
        bad = http.post("/api/forward/algo", json={"algo": "orb", "segment": "NSE_EQ", "underlying": "RELIANCE", "broker": "upstox"})
        assert bad.status_code == 422
        made = http.post("/api/forward/algo", json={"algo": "orb", "segment": "NSE_FO", "underlying": "nifty", "params": {"lots": 2}, "broker": "upstox"})
        assert made.status_code == 200, made.text
        session_id = made.json()["id"]
        manager.pump()
        detail = http.get(f"/api/forward/{session_id}").json()
        assert detail["kind"] == "algo" and detail["algo"]["orb"]["start"] == "09:15" and detail["algo"]["orb"]["end"] == "09:30"
        assert "chain" in detail
        listed = http.get("/api/forward").json()
        assert listed[0]["algo_name"] == "Opening range breakout"
        assert http.post(f"/api/forward/{session_id}/squareoff").status_code == 409, "no position yet"
        assert http.post("/api/forward/999/squareoff").status_code == 404
        assert http.post(f"/api/forward/{session_id}/legs/1-0/squareoff").status_code == 409, "no open leg yet"
        assert http.post(f"/api/forward/{session_id}/legs/abc/squareoff").status_code == 422
        assert http.post("/api/forward/999/legs/1-0/squareoff").status_code == 404
        changed = http.put(f"/api/forward/{session_id}/params", json={"params": {"profit_book": 600}})
        assert changed.status_code == 200 and changed.json()["params"]["profit_book"] == 600
        assert http.put(f"/api/forward/{session_id}/params", json={"params": {"reference": "future"}}).status_code == 422
        import sqlite3
        saved = json.loads(paper._db().execute("SELECT params_json FROM forward_sessions WHERE id=?", (session_id,)).fetchone()["params_json"])
        assert saved["strategy"]["params"]["profit_book"] == 600, "kept after a restart"
        assert http.get(f"/api/forward/{session_id}").json()["algo"]["params"]["profit_book"] == 600
        assert http.post(f"/api/forward/{session_id}/halt").json() == {"halted": True}
        assert http.post("/api/forward/9999/halt").status_code == 404
        assert http.get(f"/api/forward/{session_id}/report.xlsx").status_code == 200


def test_trade_dte_is_parsed_into_a_sorted_list():
    assert algos.validate("orb", {"trade_dte": "4, 0,4"}, "NSE_FO")["trade_dte"] == [0, 4]
    assert algos.validate("orb", {"trade_dte": [3, 1]}, "NSE_FO")["trade_dte"] == [1, 3]
    assert algos.validate("orb", {}, "NSE_FO")["trade_dte"] == []


def test_algo_leg_square_off_keeps_the_test_running():
    run = scalper_entry()
    position = run.state["open"][0]
    exit_price = run.session.square_off_leg(at("09:36", 3), position, 0, None)
    closed = run.state["closed"][-1]
    assert closed["exit_reason"] == "manual_square_off" and closed["legs"][0]["exit"] == exit_price
    assert not run.state["open"] and run.a["machine"] != "HALTED"


# ------------------------------------------------------------------------------------------------ restarts
def test_profit_lock_survives_a_restart_and_sells_at_a_gap():
    run = orb_entry(profit_lock_at=1000, profit_lock_keep=400, trail_breakeven_r=0)
    leg, plan = run.state["open"][0]["legs"][0], run.state["open"][0]["exit_plan"]
    lock_tick(run, at("09:38", 1), leg, plan["lock_arm_price"] + 2)
    again = Run("orb", start="09:45", state=json.loads(json.dumps(run.state)), profit_lock_at=1000, profit_lock_keep=400, trail_breakeven_r=0)
    plan = again.state["open"][0]["exit_plan"]
    assert plan["locked"] is True
    lock_tick(again, at("09:45", 2), leg, plan["lock_price"] - 10)
    trade = again.state["closed"][-1]
    assert trade["exit_reason"] == "profit_lock" and trade["legs"][0]["exit"] == pytest.approx(plan["lock_price"] - 10), "sold at the real bid, not at the missed price"


def test_profit_lock_gives_way_to_the_stop_and_the_square_off():
    run = orb_entry(profit_lock_at=1000, trail_breakeven_r=0)
    leg, plan = run.state["open"][0]["legs"][0], run.state["open"][0]["exit_plan"]
    lock_tick(run, at("09:38", 1), leg, plan["lock_arm_price"] + 1)
    run.tick(at("09:39", 1), "IDX", plan["stop_ref"] - 1)
    assert run.state["closed"][-1]["exit_reason"] == "stop" and not run.state["open"]
    run = orb_entry(profit_lock_at=1000, trail_breakeven_r=0)
    leg, plan = run.state["open"][0]["legs"][0], run.state["open"][0]["exit_plan"]
    lock_tick(run, at("09:38", 1), leg, plan["lock_arm_price"] + 1)
    lock_tick(run, at("15:15", 1), leg, plan["lock_arm_price"] + 1)
    assert run.state["closed"][-1]["exit_reason"] == "square_off"


def test_profit_lock_without_a_bid_uses_the_last_price():
    run = orb_entry(profit_lock_at=1000, trail_breakeven_r=0)
    leg, plan = run.state["open"][0]["legs"][0], run.state["open"][0]["exit_plan"]
    run.tick(at("09:38", 1), leg["key"], plan["lock_arm_price"], bid=None, ask=None)
    assert plan["locked"]
    run.tick(at("09:38", 2), leg["key"], plan["lock_price"] - 1, bid=0.0, ask=None)
    assert run.state["closed"][-1]["legs"][0]["exit"] == pytest.approx(plan["lock_price"] - 1)


def test_every_model_shares_no_state_when_two_tests_run_side_by_side():
    one, two = orb_entry(profit_lock_at=1000, trail_breakeven_r=0), orb_entry()
    leg, plan = one.state["open"][0]["legs"][0], one.state["open"][0]["exit_plan"]
    lock_tick(one, at("09:38", 1), leg, plan["lock_arm_price"])
    assert plan["locked"] and not two.state["open"][0]["exit_plan"]["locked"] and two.session.p["profit_lock_at"] == 0


def test_restart_during_the_day_does_not_count_volume_twice():
    spot = range_candles()
    broker = CandleBroker({"IDX": spot, "FUT": future_volume(spot)})
    run = Run("orb", start="09:30", broker=broker)
    run.volume = 1_000_000.0
    run.tick(at("09:30", 5), "FUT", 25550.0, volume=run.volume)
    run.tick(at("09:30", 6), "IDX", 25520.0)
    more = spot + [candle("09:30", 25520, 25530, 25510, 25520)]
    broker = CandleBroker({"IDX": more, "FUT": future_volume(more)})
    again = Run("orb", start="09:31", state=json.loads(json.dumps(run.state)), broker=broker)
    assert again.a["vol"] == pytest.approx(160_000.0)
    again.tick(at("09:31", 5), "FUT", 25550.0, volume=1_010_000.0)      # traded while the app was closed, already in the candles
    again.tick(at("09:31", 6), "FUT", 25550.0, volume=1_010_500.0)
    assert again.a["vol"] == pytest.approx(160_500.0)

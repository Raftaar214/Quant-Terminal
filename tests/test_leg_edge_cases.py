"""Edge cases for manual leg execution and the margin estimate. Every expected number is worked out by hand."""
from __future__ import annotations

import time
from datetime import datetime

import pytest

from app import legs, paper
from app.engine import estimate_margin
from app.strategy_spec import SpecError

R = {"options": {"buy": 0.07213, "sell": 0.19213}, "futures": {"buy": 0.004525, "sell": 0.054685}, "equity_delivery": {"buy": 0.1188, "sell": 0.1038}}
FRI, MON = "2026-11-20", "2026-11-23"
SPOT, LOT = 26000.0, 65


def row(key, segment, kind, underlying, expiry, strike, units, under_key, under_type):
    return {"key": key, "symbol": key, "segment": segment, "type": kind, "underlying": underlying, "underlying_key": under_key, "underlying_type": under_type,
            "expiry": expiry, "strike": strike, "units_per_lot": units}


FOUND = {r["key"]: r for r in [
    row("EQ", "NSE_EQ", "EQ", "RELIANCE", "", 0, 1, "EQ", "EQUITY"),
    row("CE", "NSE_FO", "CE", "NIFTY", "2026-11-24", 26000, LOT, "IDX", "INDEX"),
    row("PE", "NSE_FO", "PE", "NIFTY", "2026-11-24", 26000, LOT, "IDX", "INDEX"),
    row("CE_FAR", "NSE_FO", "CE", "NIFTY", "2026-12-29", 26000, LOT, "IDX", "INDEX"),
    row("TODAY", "NSE_FO", "CE", "NIFTY", FRI, 26000, LOT, "IDX", "INDEX"),
    row("NG", "MCX_FO", "CE", "NATURALGAS", "2026-11-25", 315, 1250, "NGF", "COM"),
]}


def at(day, hhmm, second=0):
    return datetime.fromisoformat(f"{day}T{hhmm}:{second:02d}")


def quotes(*keys, bid=100.0, ask=101.0):
    return {k: {"bid": bid, "ask": ask, "ltp": (bid + ask) / 2} for k in keys}


def session(picks, **options):
    return legs.LegSession(legs.build_plan("", picks, FOUND, today=FRI, **options), R)


# ---------- execution ----------

def test_equity_never_fills_in_pre_open_or_after_continuous_trading():
    s = session([{"key": "EQ", "action": "BUY", "lots": 1}])
    s.fill_from_quotes(at(FRI, "09:05"), quotes("EQ"))
    s.on_tick(at(FRI, "09:05", 30), "EQ", 1300.0)
    assert not s.state["open"], "a pre-open price is not a trade"
    s.on_tick(at(FRI, "09:15", 2), "EQ", 1301.0)
    assert s.state["open"][0]["legs"][0]["entry"] == 1301.0 and s.state["open"][0]["legs"][0]["filled_at"] == "ltp"
    late = session([{"key": "EQ", "action": "BUY", "lots": 1}])
    late.fill_from_quotes(at(FRI, "15:20"), quotes("EQ"))
    assert not late.state["open"], "continuous equity trading ends at 15:15 from 3 Aug 2026"
    assert legs.session_end("NSE_EQ", "2026-07-31") == "15:29" and legs.session_end("NSE_EQ", FRI) == "15:14"


def test_basket_fills_together_only_when_every_market_is_open():
    s = session([{"key": "CE", "action": "SELL", "lots": 1}, {"key": "NG", "action": "SELL", "lots": 1}])
    s.fill_from_quotes(at(FRI, "20:00"), quotes("CE", "NG"))
    assert not s.state["open"] and "market closed for NSE_FO" in s.state["events"][-1]["text"]
    s.on_tick(at(FRI, "20:01"), "NG", 12.0)
    assert not any("entry" in l for l in s.state["pending"][0]["legs"]), "MCX must not fill alone while NSE is closed"
    s.on_tick(at(MON, "09:10"), "NG", 12.2)
    assert not any("entry" in l for l in s.state["pending"][0]["legs"]), "MCX opens at 09:00 but NSE options only at 09:15"
    s.on_tick(at(MON, "09:15", 3), "NG", 12.5)
    s.on_tick(at(MON, "09:15", 4), "CE", 99.0)
    assert [l["entry"] for l in s.state["open"][0]["legs"]] == [99.0, 12.5]


def test_no_partial_execution_when_a_leg_has_no_bid_or_ask():
    s = session([{"key": "CE", "action": "SELL", "lots": 1}, {"key": "PE", "action": "BUY", "lots": 1}])
    book = {**quotes("CE"), "PE": {"bid": 90.0, "ask": None, "ltp": 91.0}}
    s.fill_from_quotes(at(FRI, "10:00"), book)
    assert not s.state["open"] and not any("entry" in l for l in s.state["pending"][0]["legs"])
    assert "no bid or ask for PE" in s.state["events"][-1]["text"]
    s.on_tick(at(FRI, "10:00", 5), "CE", 100.5)
    s.on_tick(at(FRI, "10:00", 6), "PE", 91.5)
    assert [l["entry"] for l in s.state["open"][0]["legs"]] == [100.5, 91.5]


def test_market_order_prices_and_costs():
    s = session([{"key": "CE", "action": "SELL", "lots": 2}, {"key": "PE", "action": "BUY", "lots": 1}])
    s.fill_from_quotes(at(FRI, "10:00"), {"CE": {"bid": 120.0, "ask": 120.5, "ltp": 120.2}, "PE": {"bid": 110.0, "ask": 110.4, "ltp": 110.1}})
    ce, pe = s.state["open"][0]["legs"]
    assert (ce["entry"], ce["qty"], ce["last"]) == (120.0, 130, 120.2), "sell at the bid, 2 lots x 65"
    assert (pe["entry"], pe["qty"], pe["last"]) == (110.4, 65, 110.1), "buy at the ask"
    assert ce["entry_cost"] == pytest.approx(0.0019213 * 120.0 * 130) and pe["entry_cost"] == pytest.approx(0.0007213 * 110.4 * 65)
    # the spread shows as an immediate small loss: (120.0 - 120.2) x 130 + (110.1 - 110.4) x 65
    assert s.unrealized() == pytest.approx(-0.2 * 130 - 0.3 * 65)


def test_stops_and_targets_ignore_prices_outside_trading_hours():
    s = session([{"key": "CE", "action": "SELL", "lots": 1}], stop_loss=1000)
    s.fill_from_quotes(at(FRI, "10:00"), quotes("CE"))
    s.on_tick(at(FRI, "16:05"), "CE", 140.0)
    assert s.state["open"], "a 16:05 price must not trigger the stop"
    s.on_tick(at(MON, "09:15", 1), "CE", 141.0)
    closed = s.state["closed"][0]
    assert closed["exit_reason"] == "stop" and closed["gross_pnl"] == -(141 - 100) * 65
    assert closed["costs"] == pytest.approx(round(0.0019213 * 100 * 65 + 0.0007213 * 141 * 65, 2))
    t = session([{"key": "CE", "action": "SELL", "lots": 1}], target=1000)
    t.fill_from_quotes(at(FRI, "10:00"), quotes("CE"))
    t.on_tick(at(FRI, "10:01"), "CE", 85.0)
    assert t.state["open"], "(100 - 85) x 65 = 975 is below the 1000 target"
    t.on_tick(at(FRI, "10:02"), "CE", 84.0)
    assert t.state["closed"][0]["exit_reason"] == "target" and t.state["closed"][0]["gross_pnl"] == (100 - 84) * 65


def test_exit_time_waits_for_open_markets_and_is_checked_against_trading_hours():
    with pytest.raises(SpecError, match="outside the trading hours of CE"):
        legs.build_plan("", [{"key": "CE", "action": "SELL", "lots": 1}], FOUND, today=FRI, exit_time="22:00")
    with pytest.raises(SpecError, match="outside the trading hours of EQ"):
        legs.build_plan("", [{"key": "EQ", "action": "BUY", "lots": 1}], FOUND, today=FRI, exit_time="15:30")
    legs.build_plan("", [{"key": "CE", "action": "SELL", "lots": 1}, {"key": "NG", "action": "BUY", "lots": 1}], FOUND, today=FRI, exit_time="15:30")
    s = session([{"key": "CE", "action": "SELL", "lots": 1}], exit_time="15:00")
    s.fill_from_quotes(at(FRI, "15:10"), quotes("CE"))
    assert s.state["open"][0]["exit_after"] == f"{MON[:8]}21T15:00:00", "filled after 15:00, so the exit is the next 15:00"
    s.advance(at("2026-11-21", "15:05"))
    assert s.state["open"], "Saturday: markets closed, the time exit waits"
    s.advance(at(MON, "15:00", 1))
    assert s.state["closed"][0]["exit_reason"] == "time"


def test_contracts_expiring_today_after_the_close_are_refused():
    with pytest.raises(SpecError, match="expires today and its market has closed"):
        legs.build_plan("", [{"key": "TODAY", "action": "SELL", "lots": 1}], FOUND, today=FRI, now=at(FRI, "15:45"))
    legs.build_plan("", [{"key": "TODAY", "action": "SELL", "lots": 1}], FOUND, today=FRI, now=at(FRI, "11:00"))


def test_expiry_settlement_at_intrinsic_with_no_exit_cost():
    s = session([{"key": "CE", "action": "SELL", "lots": 1}, {"key": "PE", "action": "SELL", "lots": 1}])
    s.fill_from_quotes(at(FRI, "10:00"), quotes("CE", "PE"))
    s.on_tick(at("2026-11-24", "15:38"), "IDX", 26120.0)
    s.advance(at("2026-11-24", "15:41"))
    ce, pe = s.state["closed"][0]["legs"]
    assert (ce["exit"], pe["exit"], ce["exit_cost"], pe["exit_cost"]) == (120.0, 0.0, 0.0, 0.0)
    assert s.state["closed"][0]["gross_pnl"] == (100 - 120) * 65 + (100 - 0) * 65


# ---------- margin (NIFTY at 26000, lot 65): worst loss within a 9.15% move, plus 2% exposure per sold option ----------

def opt(action, kind, strike, price, lots=1):
    return {"action": action, "type": kind, "strike": strike, "qty": lots * LOT, "price": price}


X = 0.0915 * SPOT          # 2379 points: the price scan range for NIFTY
EXP = 0.02 * SPOT * LOT    # exposure for one sold lot


@pytest.mark.parametrize("name, position, expected", [
    ("short call: a 9.15% rise less the premium", [opt("SELL", "CE", 26000, 120)], (X - 120) * LOT + EXP),
    ("short straddle: one side moves, both premiums cushion", [opt("SELL", "CE", 26000, 120), opt("SELL", "PE", 26000, 110)], (X - 230) * LOT + 2 * EXP),
    ("short strangle", [opt("SELL", "CE", 26300, 40), opt("SELL", "PE", 25700, 35)], (X - 300 - 75) * LOT + 2 * EXP),
    ("bull call spread: debit paid", [opt("BUY", "CE", 26000, 150), opt("SELL", "CE", 26200, 70)], 80 * LOT + EXP),
    ("bear call spread: width less credit", [opt("SELL", "CE", 26000, 150), opt("BUY", "CE", 26200, 70)], (200 - 80) * LOT + EXP),
    ("iron condor", [opt("SELL", "CE", 26200, 70), opt("BUY", "CE", 26400, 30), opt("SELL", "PE", 25800, 60), opt("BUY", "PE", 25600, 25)], (200 - 75) * LOT + 2 * EXP),
    ("call ratio: one call uncovered", [opt("BUY", "CE", 26000, 150), opt("SELL", "CE", 26200, 70, lots=2)],
     (2 * (X - 200 - 70) - (X - 150)) * LOT + 2 * EXP),
    ("long call: premium only", [opt("BUY", "CE", 26000, 150)], 150 * LOT),
    ("long straddle", [opt("BUY", "CE", 26000, 150), opt("BUY", "PE", 26000, 140)], 290 * LOT),
    ("short straddle + bought put: the rise is the worse side", [opt("SELL", "CE", 26000, 120), opt("SELL", "PE", 26000, 110), opt("BUY", "PE", 25800, 50)],
     (X - 120 - 110 + 50) * LOT + 2 * EXP),
    ("short future", [{"action": "SELL", "type": "FUT", "strike": 0, "qty": LOT, "price": 26050}], (SPOT + X - 26050) * LOT + 0.02 * 26050 * LOT),
    ("long future", [{"action": "BUY", "type": "FUT", "strike": 0, "qty": LOT, "price": 26050}], (26050 - (SPOT - X)) * LOT + 0.02 * 26050 * LOT),
])
def test_margin_by_hand(name, position, expected):
    assert estimate_margin("NIFTY", position, SPOT) == pytest.approx(expected), name


def test_margin_on_expiry_day_adds_two_percent_per_sold_option():
    straddle = [opt("SELL", "CE", 26000, 120), opt("SELL", "PE", 26000, 110)]
    assert estimate_margin("NIFTY", straddle, SPOT, expiry_day=True) == pytest.approx((X - 230) * LOT + 4 * EXP)


def test_margin_rises_as_expiry_nears_and_premiums_shrink():
    """The same short straddle needs more margin as its premium decays: less premium cushions the move."""
    three_days = estimate_margin("NIFTY", [opt("SELL", "CE", 26000, 130), opt("SELL", "PE", 26000, 130)], SPOT)
    one_day = estimate_margin("NIFTY", [opt("SELL", "CE", 26000, 70), opt("SELL", "PE", 26000, 70)], SPOT)
    expiry_day = estimate_margin("NIFTY", [opt("SELL", "CE", 26000, 30), opt("SELL", "PE", 26000, 30)], SPOT, expiry_day=True)
    assert three_days < one_day < expiry_day
    assert one_day - three_days == pytest.approx((260 - 140) * LOT)
    assert expiry_day - one_day == pytest.approx((140 - 60) * LOT + 2 * EXP)


def test_leg_margin_for_other_segments():
    ng = session([{"key": "NG", "action": "SELL", "lots": 1}])
    ng.fill_from_quotes(at(FRI, "20:00"), quotes("NG", bid=12.0, ask=12.1))
    ng.state["spot"]["NATURALGAS"] = 320.0
    # configured MCX rates: a 15% rise to 368 costs 368 - 315 - 12.05 (today's price) per unit, plus 1% exposure
    assert legs.margin_status(ng.plan, ng.state)["margin_used"] == pytest.approx((368 - 315 - 12.05) * 1250 + 0.01 * 320 * 1250)
    eq = session([{"key": "EQ", "action": "BUY", "lots": 10}])
    eq.fill_from_quotes(at(FRI, "10:00"), quotes("EQ", bid=1299.0, ask=1300.0))
    assert legs.margin_status(eq.plan, eq.state)["margin_used"] == pytest.approx(10 * 1299.5), "delivery: full value at the last price"


def test_open_position_margin_uses_todays_price():
    s = session([{"key": "CE", "action": "SELL", "lots": 1}, {"key": "PE", "action": "SELL", "lots": 1}])
    s.fill_from_quotes(at(FRI, "10:00"), quotes("CE", "PE", bid=130.0, ask=131.0))
    s.state["spot"]["NIFTY"] = SPOT
    entry = legs.margin_status(s.plan, s.state)["margin_used"]
    s.on_tick(at(MON, "10:00"), "CE", 40.0)
    s.on_tick(at(MON, "10:00", 1), "PE", 40.0)
    later = legs.margin_status(s.plan, s.state)["margin_used"]
    assert entry == pytest.approx((X - 261) * LOT + 2 * EXP) and later == pytest.approx((X - 80) * LOT + 2 * EXP)


def test_calendar_spread_benefit_is_removed_on_the_near_expiry_day():
    s = session([{"key": "CE", "action": "SELL", "lots": 1}, {"key": "CE_FAR", "action": "BUY", "lots": 1}])
    s.fill_from_quotes(at(FRI, "10:00"), {"CE": {"bid": 120.0, "ask": 121.0}, "CE_FAR": {"bid": 300.0, "ask": 301.0}})
    s.state["spot"]["NIFTY"] = SPOT
    # normal day: the far call covers the near one, risk is the net debit (301 - 120) x 65, plus exposure on the sold call
    assert legs.margin_status(s.plan, s.state)["margin_used"] == pytest.approx(181 * LOT + EXP)
    s.state["day"] = "2026-11-24"
    # near expiry day: the near call is margined alone (move less premium, 2% + 2%), the far call counts its premium
    assert legs.margin_status(s.plan, s.state)["margin_used"] == pytest.approx((X - 120) * LOT + 2 * EXP + 301 * LOT)


def test_margin_rises_when_a_hedge_leg_is_gone():
    s = session([{"key": "CE", "action": "SELL", "lots": 1}, {"key": "PE", "action": "SELL", "lots": 1}])
    s.fill_from_quotes(at(FRI, "10:00"), quotes("CE", "PE"))
    s.state["spot"]["NIFTY"] = SPOT
    both = legs.margin_status(s.plan, s.state)["margin_used"]
    s.state["open"][0]["legs"][1].update(exit=50.0, exit_ts="x", reason="stop", exit_cost=0.0, pnl=0.0)
    one = legs.margin_status(s.plan, s.state)["margin_used"]
    assert both == pytest.approx((X - 201) * LOT + 2 * EXP) and one == pytest.approx((X - 100.5) * LOT + EXP)


# ---------- manager ----------

def test_execution_does_not_use_an_old_order_book(workspace, monkeypatch):
    from test_live_paper import FakeBroker

    class Broker(FakeBroker):
        calls = []

        def quotes(self, keys):
            Broker.calls.append(list(keys))
            return quotes(*keys, bid=130.0, ask=131.0)

    broker = Broker()
    manager = paper.ForwardManager(broker_factory=lambda name: broker, clock=lambda: at(FRI, "10:00"))
    manager._brokers["upstox"] = broker
    manager._quotes[("upstox", "CE")] = {"ltp": 100.0, "bid": 99.0, "ask": 101.0, "at": time.monotonic() - 600}
    plan = legs.build_plan("", [{"key": "CE", "action": "SELL", "lots": 1}], FOUND, today=FRI)
    session_id = manager.create("x", "upstox", plan, plan["underlyings"], R, None, kind="legs")
    shown = paper.get_session(session_id, manager)
    assert Broker.calls == [["CE"]] and shown["open"][0]["legs"][0]["entry"] == 130.0, "a 10 minute old book is refreshed before executing"
    Broker.calls.clear()
    manager._quotes[("upstox", "PE")] = {"ltp": 100.0, "bid": 99.0, "ask": 101.0, "at": time.monotonic()}
    plan = legs.build_plan("", [{"key": "PE", "action": "SELL", "lots": 1}], FOUND, today=FRI)
    session_id = manager.create("x", "upstox", plan, plan["underlyings"], R, None, kind="legs")
    assert Broker.calls == [] and paper.get_session(session_id, manager)["open"][0]["legs"][0]["entry"] == 99.0


def test_waiting_legs_are_listed_on_the_session(workspace):
    from test_live_paper import FakeBroker
    broker = FakeBroker()
    manager = paper.ForwardManager(broker_factory=lambda name: broker, clock=lambda: at(FRI, "20:00"))
    plan = legs.build_plan("", [{"key": "CE", "action": "SELL", "lots": 1}, {"key": "NG", "action": "BUY", "lots": 2}], FOUND, today=FRI)
    session_id = manager.create("x", "upstox", plan, plan["underlyings"], R, None, kind="legs")
    shown = paper.get_session(session_id, manager)
    assert shown["open_positions"] == 0 and [(l["key"], l["qty"]) for l in shown["pending_legs"]] == [("CE", 65), ("NG", 2500)]


def test_manual_trade_leg_squared_off_by_hand():
    s = session([{"key": "CE", "action": "SELL", "lots": 1}, {"key": "PE", "action": "BUY", "lots": 1}])
    s.fill_from_quotes(at(FRI, "10:00"), {"CE": {"bid": 120.0, "ask": 120.5, "ltp": 120.2}, "PE": {"bid": 110.0, "ask": 110.4, "ltp": 110.1}})
    position = s.state["open"][0]
    s.square_off_leg(at(FRI, "11:00"), position, 1, 105.0)
    pe = position["legs"][1]
    assert (pe["exit"], pe["reason"]) == (105.0, "manual_square_off") and pe["pnl"] == pytest.approx((105.0 - 110.4) * 65)
    assert s.state["open"] and not s.state["finished"], "the sold call is still open"
    s.square_off_leg(at(FRI, "11:01"), position, 0, None)
    assert not s.state["open"] and s.state["closed"][-1]["exit_reason"] == "manual_square_off" and s.state["finished"]


# ---------- stop and target typed by hand on one leg ----------

def two_legs():
    s = session([{"key": "CE", "action": "SELL", "lots": 1}, {"key": "PE", "action": "BUY", "lots": 1}])
    s.fill_from_quotes(at(FRI, "10:00"), {"CE": {"bid": 100.0, "ask": 100.5, "ltp": 100.0}, "PE": {"bid": 80.0, "ask": 80.0, "ltp": 80.0}})
    return s, s.state["open"][0]


def test_typed_stop_closes_only_its_leg_at_the_tick_that_reaches_it():
    s, position = two_legs()
    ce, pe = position["legs"]                                    # CE sold at 100, PE bought at 80
    s.set_leg_levels(at(FRI, "10:05"), position, 0, stop=130.0, target=None)
    assert ce["user_stop"] == 130.0 and "SELL CE @ 100.00" in s.state["events"][-1]["text"] and "stop 130.00" in s.state["events"][-1]["text"]
    s.on_tick(at(FRI, "10:06"), "CE", 129.5)
    assert "exit" not in ce
    s.on_tick(at(FRI, "10:07"), "CE", 131.0)
    assert (ce["exit"], ce["reason"]) == (131.0, "manual_stop") and "exit" not in pe and s.state["open"] == [position]
    assert s.state["events"][-1]["text"].startswith("Your stop hit: BUY CE @ 131.00")


def test_typed_target_on_a_bought_leg_and_the_trade_ends_when_all_legs_are_out():
    s, position = two_legs()
    ce, pe = position["legs"]
    s.set_leg_levels(at(FRI, "10:05"), position, 1, stop=60.0, target=95.0)
    s.set_leg_levels(at(FRI, "10:05"), position, 0, stop=None, target=70.0)
    s.on_tick(at(FRI, "10:06"), "PE", 96.0)
    assert (pe["exit"], pe["reason"]) == (96.0, "manual_target")
    s.on_tick(at(FRI, "10:08"), "CE", 69.0)
    assert ce["reason"] == "manual_target" and not s.state["open"] and s.state["finished"]
    assert s.state["closed"][-1]["exit_reason"] == "manual_target"


def test_typed_levels_ignore_prices_outside_trading_hours():
    s, position = two_legs()
    s.set_leg_levels(at(FRI, "10:05"), position, 0, stop=130.0, target=None)
    s.on_tick(at(FRI, "16:05"), "CE", 150.0)
    assert "exit" not in position["legs"][0], "a 16:05 price must not trigger the typed stop"


def test_clearing_and_refusing_typed_levels():
    s, position = two_legs()
    ce, pe = position["legs"]
    s.set_leg_levels(at(FRI, "10:05"), position, 0, stop=130.0, target=None)
    s.set_leg_levels(at(FRI, "10:06"), position, 0, stop=None, target=None)
    assert "user_stop" not in ce
    s.on_tick(at(FRI, "10:07"), "CE", 140.0)
    assert "exit" not in ce
    with pytest.raises(ValueError, match="above"):
        s.set_leg_levels(at(FRI, "10:08"), position, 0, stop=120.0, target=None)       # sold leg last 140
    with pytest.raises(ValueError, match="below"):
        s.set_leg_levels(at(FRI, "10:08"), position, 1, stop=85.0, target=None)        # bought leg last 80
    with pytest.raises(ValueError):
        s.set_leg_levels(at(FRI, "10:08"), position, 1, stop=-1.0, target=None)
    with pytest.raises(LookupError):
        s.set_leg_levels(at(FRI, "10:08"), position, 5, stop=70.0, target=None)


def test_manager_sets_typed_levels_only_on_manual_leg_trades(workspace):
    from test_live_paper import FakeBroker
    from conftest import base_strategy
    broker = FakeBroker()
    manager = paper.ForwardManager(broker_factory=lambda name: broker, clock=lambda: at(FRI, "10:00"))
    manager._brokers["upstox"] = broker
    manager._quotes[("upstox", "CE")] = {"ltp": 100.0, "bid": 100.0, "ask": 101.0, "at": time.monotonic()}
    plan = legs.build_plan("", [{"key": "CE", "action": "SELL", "lots": 1}], FOUND, today=FRI)
    session_id = manager.create("x", "upstox", plan, plan["underlyings"], R, None, kind="legs")
    assert manager.set_leg_levels(session_id, "1-0", 150.0, 50.0) == {"leg": "1-0", "stop": 150.0, "target": 50.0}
    leg = paper.get_session(session_id, manager)["open"][0]["legs"][0]
    assert (leg["user_stop"], leg["user_target"]) == (150.0, 50.0), "saved with the test"
    with pytest.raises(LookupError):
        manager.set_leg_levels(session_id, "9-0", 150.0, None)
    with pytest.raises(KeyError):
        manager.set_leg_levels(999, "1-0", 150.0, None)
    strategy_id = manager.create("s", "upstox", base_strategy(), ["NIFTY"], R)
    with pytest.raises(ValueError, match="manual leg trades only"):
        manager.set_leg_levels(strategy_id, "1-0", 150.0, None)

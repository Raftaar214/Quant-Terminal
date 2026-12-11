"""Mother candle inside-bar breakout: the setup rules, the live paper algo, restarts and failure cases, and its backtest.
Every price here is synthetic. No order is ever sent to a broker."""
from __future__ import annotations

from copy import deepcopy
from datetime import timedelta

import numpy as np
import pytest

from app import algo_backtest, algos, mother
from app.brokers.base import BrokerError
from app.strategy_spec import SpecError
from test_algos import DAY, RATES, STRIKES, UNITS, CandleBroker, Run, at, candle, fake_info, key, make_plan

BASE = 25500.0
# (open, high, low, close) of five-minute candles, added to BASE: the two worked examples of the strategy
BEAR = [(100, 110, 90, 105), (104, 108, 96, 102), (102, 107, 95, 98), (97, 99, 88, 89)]          # sell below 88, stop 99, target 77
BULL = [(100, 110, 90, 95), (96, 108, 94, 102), (102, 109, 95, 105), (109, 115, 106, 113)]       # buy above 115, stop 106, target 124


def minute_path(o, h, l, c, down_first):
    """Five one-minute closes of a candle, first and last at its open and close, touching its high and low in between."""
    return [o, l if down_first else h, (o + c) / 2, h if down_first else l, c]


def five(run, start, bars, stop_before_last_tick=False):
    """Tick whole five-minute candles, starting at `start`. Returns the time after the last one."""
    moment = at(start)
    for o, h, l, c in bars:
        for i, px in enumerate(minute_path(o, h, l, c, c >= o)):
            run.tick(moment + timedelta(minutes=i, seconds=20), "IDX", BASE + px)
        moment += timedelta(minutes=5)
    return moment


def price(run, hhmm, value, second=1):
    moment = at(hhmm, second)
    run.tick(moment, "IDX", BASE + value)
    return moment


def ready(bars=BEAR, start="09:15", **params):
    params.setdefault("stale_quote_sec", 30)                                  # the options tick once here, not every second
    run = Run("mother", **params)
    end = five(run, start, bars)
    run.chain(end - timedelta(seconds=5), BASE + bars[-1][3])
    run.session.advance(end)
    return run, end.strftime("%H:%M")


def m(run):
    return run.a["mother"]


def setups(run, status=None):
    return [s for s in m(run)["setups"] if status is None or s["status"] == status]


# ------------------------------------------------------------------------------------------------ the setup rules
def bars(*rows, start=555):
    return [{"m": start + 5 * i, "t": f"{(start + 5 * i) // 60:02d}:{(start + 5 * i) % 60:02d}", "o": o, "h": h, "l": l, "c": c, "n": 5} for i, (o, h, l, c) in enumerate(rows)]


def rules(**over):
    return algos.validate("mother", over, "NSE_FO")


def test_bearish_example_gives_a_sell_setup():
    s = mother.find_setup(bars(*BEAR), 3, rules(), [])
    assert (s["side"], s["level"], s["opposite"], s["stop"], s["mother_t"], s["t"], s["number"]) == ("PE", 88, 99, 99, "09:15", "09:30", 3)
    assert s["ok"]


def test_bullish_example_gives_a_buy_setup():
    s = mother.find_setup(bars(*BULL), 3, rules(), [])
    assert (s["side"], s["level"], s["stop"]) == ("CE", 115, 106)


def test_inside_candles_may_wick_outside_but_must_close_inside():
    wick = [BEAR[0], (104, 112, 85, 102), BEAR[2], BEAR[3]]
    assert mother.find_setup(bars(*wick), 3, rules(), [])["ok"]
    assert mother.find_setup(bars(*wick), 3, rules(inside_mode="full"), []) is None
    closes_out = [BEAR[0], (104, 112, 85, 89), BEAR[2], BEAR[3]]
    assert mother.find_setup(bars(*closes_out), 3, rules(), []) is None
    at_the_edge = [BEAR[0], (104, 110, 85, 90), BEAR[2], BEAR[3]]           # a close exactly on the mother's low is not inside
    assert mother.find_setup(bars(*at_the_edge), 3, rules(), []) is None


def test_breakout_must_close_outside_by_the_allowed_candle():
    inside = (100, 104, 97, 101)
    small = (100, 101, 99.5, 100)                                             # the next candle closes outside this one, so it is no mother
    assert mother.find_setup(bars(BEAR[0], small, BEAR[2], inside, BEAR[3]), 4, rules(), [])["number"] == 4
    assert mother.find_setup(bars(BEAR[0], BEAR[1], BEAR[2], inside, BEAR[3]), 4, rules(), [])["number"] == 3, "the nearer mother is used"
    late = bars((100, 130, 80, 105), (100, 101, 99, 100), (100, 111, 99, 110), (110, 111, 94, 95), inside, (97, 99, 70, 79))
    assert mother.find_setup(late, 5, rules(), []) is None, "the fifth candle after the mother is too late"
    assert mother.find_setup(late, 5, rules(break_by=5), [])["number"] == 5
    only_wick = bars(*BEAR[:3], (97, 99, 80, 95))
    assert mother.find_setup(only_wick, 3, rules(), []) is None, "a wick outside is not a breakout"


def test_breakout_on_the_second_candle_is_not_a_setup():
    assert mother.find_setup(bars(BEAR[0], BEAR[1], (102, 104, 80, 85)), 2, rules(), []) is None


def test_candles_with_a_gap_in_time_are_not_a_setup():
    rows = bars(*BEAR)
    for row in rows[2:]:
        row["m"] += 5
    assert mother.find_setup(rows, 3, rules(), []) is None


def test_breakout_seen_for_too_few_minutes_is_not_a_setup():
    rows = bars(*BEAR)
    rows[3]["n"] = 1
    assert mother.find_setup(rows, 3, rules(), []) is None


def test_a_flat_breakout_candle_is_not_a_setup():
    assert mother.find_setup(bars(*BEAR[:3], (89, 89, 89, 89)), 3, rules(), []) is None


def test_breakout_size_filters_and_colour():
    rows = bars(*BEAR)
    size = 100 * 11 / 89
    assert mother.find_setup(rows, 3, rules(min_break_pct=round(size - 0.01, 2) if size < 5 else 5), [])["ok"]
    strong = mother.find_setup(rows, 3, rules(min_break_atr=1.5), [5.0] * 14)
    assert strong["atr_x"] == pytest.approx(11 / ((5.0 * 11 + 20 + 12 + 12) / 14)), "the average is of the 14 candles before the breakout"
    weak = mother.find_setup(rows, 3, rules(min_break_atr=1.5), [20.0] * 14)
    assert weak["ok"] is False and any(c["ok"] is False and "average" in c["name"] for c in weak["checks"])
    assert mother.find_setup(rows, 3, rules(min_break_atr=0.5), [])["ok"] is False, "without 14 earlier candles the average is unknown"
    assert mother.find_setup(rows, 3, rules(same_colour=True), []) is None, "a green mother and a sell: not the same colour"
    red = bars((105, 110, 90, 100), *BEAR[1:])
    assert mother.find_setup(red, 3, rules(same_colour=True), [])["ok"]


def test_close_must_be_far_enough_beyond_the_mother():
    rows = bars((10100, 10110, 10090, 10105), (10104, 10108, 10096, 10102), (10102, 10107, 10095, 10098), (10097, 10099, 10070, 10075))     # closes 15 = 0.149% below 10090
    assert mother.find_setup(rows, 3, rules(min_close_pct=0.14), [])["ok"]
    weak = mother.find_setup(rows, 3, rules(min_close_pct=0.15), [])
    assert weak["ok"] is False and weak["checks"][0]["value"] == "0.149%"
    up = bars((10100, 10110, 10090, 10095), (10096, 10108, 10094, 10102), (10102, 10109, 10095, 10105), (10109, 10131, 10106, 10130))      # 20 = 0.197% above 10110
    assert mother.find_setup(up, 3, rules(min_close_pct=0.19), [])["ok"]
    assert mother.find_setup(up, 3, rules(min_close_pct=0.2), [])["ok"] is False
    assert "0.15% beyond the mother" in algos.mother_rules_text(rules(min_close_pct=0.15))


def test_a_model_saved_before_the_filter_existed_still_runs():
    run = Run("mother", stale_quote_sec=30)
    del run.plan["params"]["min_close_pct"]
    end = five(run, "09:15", BEAR)
    run.chain(end - timedelta(seconds=5), BASE + 89)
    run.session.advance(end)
    price(run, "09:35", 87.9)
    assert run.state["open"] and algos.view(run.plan, run.state)["mother"]["rules"]


def test_breakeven_moves_the_stop_to_the_entry_after_one_r():
    run, now = ready(target_r=5, trail_breakeven_r=1)
    price(run, now, 87.9)
    price(run, now, 76.7, 5)
    assert run.state["open"][0]["exit_plan"]["stop_ref"] == 25587.9 and "stop moved to entry" in algos.mother_rules_text(run.plan["params"])
    price(run, now, 88.0, 8)
    assert run.state["closed"][0]["exit_reason"] == "stop"


def test_half_candle_stop():
    assert mother.find_setup(bars(*BEAR), 3, rules(stop_basis="half"), [])["stop"] == pytest.approx(93.5)


def test_bars_are_built_only_from_finished_candles():
    minutes = [candle(f"09:{15 + i}", 100 + i, 101 + i, 99 + i, 100 + i) for i in range(9)]
    assert [b["t"] for b in mother.bars_of(minutes, 5, 555, 9 * 60 + 24)] == ["09:15"]
    done = mother.bars_of(minutes, 5, 555, 9 * 60 + 25)
    assert [(b["t"], b["o"], b["h"], b["l"], b["c"], b["n"]) for b in done] == [("09:15", 100, 105, 99, 104, 5), ("09:20", 105, 109, 104, 108, 4)]


# ------------------------------------------------------------------------------------------------ live entries and exits
def test_sell_setup_buys_an_at_the_money_put_below_the_breakout_low():
    run, now = ready()
    assert setups(run, "waiting") and not run.state["open"], "the breakout candle itself is not an entry"
    price(run, now, 88.0)
    assert not run.state["open"], "a touch is not a break"
    price(run, now, 87.9, 5)
    leg = run.state["open"][0]["legs"][0]
    assert (leg["label"], leg["entry"]) == ("NIFTY 25600 PE", run.quotes[key(25600, "PE")]["ask"])
    plan = run.state["open"][0]["exit_plan"]
    assert (plan["entry_ref"], plan["stop_ref"], plan["target_ref"]) == (25587.9, 25599.0, 25576.8)
    assert setups(run, "traded")


def test_buy_setup_buys_a_call_and_exits_at_the_target_at_the_bid():
    run, now = ready(BULL)
    price(run, now, 115.1)
    assert run.state["open"][0]["legs"][0]["label"] == "NIFTY 25600 CE"
    price(run, now, 124.1, 8)
    assert run.state["open"], "9.1 points of risk above an entry at 115.1"
    price(run, now, 124.3, 9)
    trade = run.state["closed"][0]
    assert (trade["exit_reason"], trade["legs"][0]["exit_at"]) == ("target", "bid")


def test_stop_exit_at_the_other_end_of_the_breakout_candle():
    run, now = ready()
    price(run, now, 87.9)
    price(run, now, 98.9, 10)
    assert run.state["open"]
    price(run, now, 99.0, 20)
    assert run.state["closed"][0]["exit_reason"] == "stop"


def test_reward_multiple_and_strikes_in_the_money():
    run, now = ready(target_r=3, itm_strikes=2)
    price(run, now, 87.9)
    position = run.state["open"][0]
    assert position["legs"][0]["label"] == "NIFTY 25700 PE" and position["exit_plan"]["target_ref"] == pytest.approx(25587.9 - 3 * 11.1)
    run, now = ready(BULL, itm_strikes=2)
    price(run, now, 115.1)
    assert run.state["open"][0]["legs"][0]["label"] == "NIFTY 25500 CE"


def test_gap_open_beyond_the_level_enters_at_the_first_price():
    run, now = ready()
    price(run, now, 84.0, 0)
    assert run.state["open"][0]["exit_plan"]["entry_ref"] == 25584.0


def test_entry_is_only_in_the_next_candle():
    run, now = ready()
    moment = five(run, now, [(89, 95, 88, 92)])
    price(run, moment.strftime("%H:%M"), 87.0)
    assert not run.state["open"] and setups(run, "expired")


def test_opposite_break_first_cancels_the_setup():
    run, now = ready()
    price(run, now, 99.1)
    price(run, now, 87.0, 10)
    assert not run.state["open"] and setups(run, "cancelled")


def test_one_trade_per_mother_setup():
    run, now = ready()
    price(run, now, 87.9)
    price(run, now, 99.5, 10)
    price(run, now, 87.0, 20)
    assert len(run.state["closed"]) == 1 and not run.state["open"]


def test_breakout_while_a_position_is_open_is_skipped():
    run, now = ready(BULL, target_r=20, feed_lost_sec=600)
    price(run, now, 115.1)
    moment = five(run, now, [(115, 130, 113, 128), (126, 129, 118, 122), (122, 128, 117, 121), (121, 133, 119, 131.5)])
    price(run, moment.strftime("%H:%M"), 134.0)
    assert len(run.state["open"]) == 1 and run.state["open"][0]["exit_plan"]["entry_ref"] == 25615.1
    assert any("a position is open" in t for t in run.events("skip"))


def test_weak_breakout_is_shown_and_not_traded():
    run, now = ready(min_break_pct=0.1)
    price(run, now, 87.0)
    assert not run.state["open"] and setups(run, "weak") and any("weak" in t for t in run.events("mother"))


def test_entry_window_max_trades_and_expiry_day():
    run, now = ready(entry_start="11:00")
    price(run, now, 87.0)
    assert not run.state["open"] and any("outside entry time" in t for t in run.events("skip"))
    run, now = ready(max_trades=1)
    price(run, now, 87.9)
    price(run, now, 99.5, 10)
    assert run.a["machine"] == "HALTED"
    run = Run("mother", expiry=DAY, trade_on_expiry_day=False)
    assert run.a["halted"].startswith("Expiry day")


def test_only_buy_or_only_sell():
    run, now = ready(sides="CE")
    price(run, now, 87.0)
    assert not run.state["open"]


def test_capital_must_cover_the_premium():
    run, now = ready(capital=1000)
    price(run, now, 87.0)
    assert not run.state["open"] and any("Capital" in t for t in run.events("skip"))


def test_square_off_and_daily_loss():
    run, now = ready(target_r=50, square_off="15:15")
    price(run, now, 87.9)
    run.session.advance(at("15:15"))
    assert run.state["closed"][0]["exit_reason"] == "square_off"
    run, now = ready(daily_loss=500)
    price(run, now, 87.9)
    k = run.state["open"][0]["legs"][0]["key"]
    run.tick(at(now, 10), k, 60.0, bid=60.0, ask=60.5)
    assert run.state["closed"][0]["exit_reason"] == "daily_loss" and run.a["halted"] == "Daily loss limit reached"


def test_stale_option_quote_is_retried_then_dropped():
    run, now = ready(stale_quote_sec=3)
    price(run, now, 88.5, 8)
    price(run, now, 87.9, 9)                                                  # the option last ticked 14 s ago
    assert not run.state["open"]
    run.chain(at(now, 12), BASE + 87)
    price(run, now, 87.5, 12)
    assert len(run.state["open"]) == 1, "the quote came back within 10 s"
    run, now = ready(stale_quote_sec=3)
    price(run, now, 88.5, 8)
    price(run, now, 87.9, 9)
    price(run, now, 87.8, 18)
    run.chain(at(now, 21), BASE + 87)
    price(run, now, 87.5, 21)
    assert not run.state["open"] and setups(run, "missed")


def test_wide_spread_is_not_traded():
    run, now = ready(max_spread_pct=0.01)
    price(run, now, 87.9)
    price(run, now, 87.8, 12)
    assert not run.state["open"] and setups(run, "missed") and any("Spread" in t for t in run.events("skip"))


def test_ema_exit_sells_after_a_close_back_across_the_average():
    run, now = ready(target_r=50, ema_exit=3, feed_lost_sec=600)
    price(run, now, 87.9)
    moment = five(run, now, [(87, 88, 70, 72), (72, 73, 55, 57)])
    assert run.state["open"], "closes below the average keep the put"
    run.chain(moment - timedelta(seconds=5), BASE + 57)
    moment = five(run, moment.strftime("%H:%M"), [(57, 98, 56, 97)])
    price(run, moment.strftime("%H:%M"), 97.0)
    assert run.state["closed"][0]["exit_reason"] == "ema_exit"


def test_ema_exit_waits_for_a_close_on_the_right_side():
    run, now = ready(target_r=50, ema_exit=200, feed_lost_sec=600)
    m(run)["prior"] = {"ranges": [10.0] * 14, "ema": 25000.0, "n": 300}        # far below: a put entered under its stop is on the wrong side from the start
    price(run, now, 87.9)
    moment = five(run, now, [(87, 90, 80, 85), (85, 88, 80, 82)])
    price(run, moment.strftime("%H:%M"), 82.0)
    assert run.state["open"]


def test_feed_gap_across_the_level_is_not_traded_late():
    run, now = ready(feed_lost_sec=10)
    price(run, now, 89.0, 1)
    price(run, now, 80.0, 40)
    assert not run.state["open"] and setups(run, "missed")


def test_kill_switch_stops_new_entries():
    run, now = ready()
    run.session.halt(at(now))
    price(run, now, 87.0)
    assert not run.state["open"]


# ------------------------------------------------------------------------------------------------ restarts and late starts
def as_minutes(rows, start="09:15"):
    out, moment = [], at(start)
    for o, h, l, c in rows:
        path = minute_path(o, h, l, c, c >= o)
        for i, px in enumerate(path):
            prev = path[i - 1] if i else o
            out.append(candle((moment + timedelta(minutes=i)).strftime("%H:%M"), BASE + prev, BASE + max(prev, px), BASE + min(prev, px), BASE + px))
        moment += timedelta(minutes=5)
    return out


def test_started_late_watches_the_current_setup_once_price_is_seen_inside():
    run = Run("mother", start="09:36", broker=CandleBroker({"IDX": as_minutes(BEAR) + [candle("09:35", 25589, 25592, 25588.5, 25590)], "FUT": []}))
    run.chain(at("09:36", 1), BASE + 90)
    assert setups(run, "waiting")
    price(run, "09:36", 90.0, 2)
    price(run, "09:36", 87.9, 3)
    assert run.state["open"]


def test_the_minute_the_broker_gives_late_is_fetched_again():
    """Upstox has the last finished minute only some seconds later, so the first load at 09:33 misses 09:32 and sees 09:33 in part."""
    full = as_minutes(BEAR)
    broker = CandleBroker({"IDX": full[:17], "FUT": []})
    run = Run("mother", start="09:33", broker=broker, stale_quote_sec=60)
    price(run, "09:33", 94.0, 30)
    price(run, "09:34", 89.5, 5)
    assert [c["t"] for c in run.a["candles"]][-2:] == ["09:31", "09:33"]
    broker.data["IDX"] = full[:19]
    run.session.advance(at("09:34", 16))
    assert [c["t"] for c in run.a["candles"]][-3:] == ["09:31", "09:32", "09:33"] and run.a["candles"][-1] == full[18]
    calls = len(broker.calls)
    price(run, "09:34", 89.0, 50)
    run.chain(at("09:34", 58), BASE + 89)
    run.session.advance(at("09:35", 1))
    assert len(broker.calls) == calls and [s["t"] for s in setups(run, "waiting")] == ["09:30"]
    price(run, "09:35", 89.5, 2)
    price(run, "09:35", 87.9, 3)
    assert run.state["open"]


def test_a_candle_that_ends_before_the_late_minute_comes_waits_for_it():
    full = as_minutes(BEAR)
    broker = CandleBroker({"IDX": full[:18], "FUT": []})
    run = Run("mother", start="09:34", broker=broker)                          # 09:33 is missing, 09:34 is seen in part
    price(run, "09:34", 89.0, 50)
    run.session.advance(at("09:35", 1))
    assert not setups(run), "the breakout candle is not complete yet"
    broker.error = "busy"
    run.session.advance(at("09:35", 16))
    assert not setups(run)
    broker.error, broker.data["IDX"] = None, full
    run.session.advance(at("09:36", 17))
    assert [s["t"] for s in setups(run, "waiting")] == ["09:30"] and setups(run)[0]["opposite"] == BASE + 99


def test_started_after_the_break_does_not_enter_late():
    run = Run("mother", start="09:36", broker=CandleBroker({"IDX": as_minutes(BEAR) + [candle("09:35", 25589, 25592, 25586, 25590)], "FUT": []}))
    assert setups(run, "missed") and any("before the test was running" in t for t in run.events("skip"))
    run.chain(at("09:36", 1), BASE + 90)
    price(run, "09:36", 90.0, 2)
    price(run, "09:36", 87.0, 3)
    assert not run.state["open"]


def test_started_with_price_already_beyond_the_level_does_not_chase():
    run = Run("mother", start="09:35", broker=CandleBroker({"IDX": as_minutes(BEAR), "FUT": []}))
    run.chain(at("09:35", 20), BASE + 80)
    price(run, "09:35", 80.0, 21)
    price(run, "09:35", 89.0, 25)
    price(run, "09:35", 87.0, 28)
    assert not run.state["open"] and setups(run, "missed")


def test_minute_in_progress_at_the_start_keeps_its_earlier_high_and_low():
    broker = CandleBroker({"IDX": as_minutes(BEAR)[:17] + [candle("09:32", 25600, 25640, 25590, 25595)], "FUT": []})
    run = Run("mother", start="09:32", broker=broker)
    price(run, "09:32", 94.0, 30)
    price(run, "09:33", 94.0, 1)
    assert run.a["candles"][-1]["h"] == 25640


def test_restart_keeps_the_traded_setup_and_does_not_trade_it_again():
    run, now = ready()
    price(run, now, 87.9)
    price(run, now, 99.5, 10)
    broker = CandleBroker({"IDX": as_minutes(BEAR), "FUT": []})
    again = Run("mother", start=now, state=run.state, broker=broker)
    again.session.prepare_day(at(now, 30), broker)
    again.chain(at(now, 31), BASE + 89)
    price(again, now, 89.0, 32)
    price(again, now, 87.0, 33)
    assert len(again.state["closed"]) == 1 and not again.state["open"]


def test_restart_with_a_position_exits_if_the_stop_was_hit_meanwhile():
    run, now = ready()
    price(run, now, 87.9)
    rows = as_minutes(BEAR) + [candle("09:35", 25589, 25590, 25585, 25588), candle("09:36", 25588, 25600, 25587, 25590)]
    again = Run("mother", start="09:37", state=run.state, broker=CandleBroker({"IDX": rows, "FUT": []}))
    assert again.state["open"], "it waits for a live price to sell at"
    again.chain(at("09:37", 2), BASE + 90)
    assert again.state["closed"][0]["exit_reason"] == "stop"


def test_restart_with_a_position_untouched_keeps_it():
    run, now = ready()
    price(run, now, 87.9)
    rows = as_minutes(BEAR) + [candle("09:35", 25589, 25590, 25585, 25588), candle("09:36", 25588, 25592, 25582, 25585)]
    again = Run("mother", start="09:37", state=run.state, broker=CandleBroker({"IDX": rows, "FUT": []}))
    again.chain(at("09:37", 2), BASE + 85)
    price(again, "09:37", 85.0, 3)
    assert again.state["open"]


def test_restart_does_not_sell_because_of_prices_before_the_stop_was_moved():
    run, now = ready(target_r=5, trail_breakeven_r=1)
    price(run, now, 87.9)
    price(run, "09:36", 92.0, 5)                                              # against the trade, but not at its stop
    price(run, "09:37", 76.7, 5)                                              # 1:1: the stop moves to 87.9
    rows = as_minutes(BEAR) + [candle("09:35", 25589, 25590, 25587, 25588), candle("09:36", 25588, 25592, 25586, 25590), candle("09:37", 25590, 25590, 25576, 25577),
                               candle("09:38", 25577, 25580, 25575, 25578)]
    again = Run("mother", start="09:39", state=deepcopy(run.state), broker=CandleBroker({"IDX": rows, "FUT": []}))
    again.chain(at("09:39", 2), BASE + 78)
    assert again.state["open"]
    rows[-1] = candle("09:38", 25577, 25589, 25575, 25578)
    once = Run("mother", start="09:39", state=run.state, broker=CandleBroker({"IDX": rows, "FUT": []}))
    once.chain(at("09:39", 2), BASE + 78)
    assert once.state["closed"][0]["exit_reason"] == "stop", "it crossed the moved stop while the app was closed"


def test_position_left_open_overnight_is_closed_next_day():
    run, now = ready()
    price(run, now, 87.9)
    session = run.attach(algos.AlgoSession(run.plan, RATES, run.state))
    session.prepare_day(at("09:14", day="2026-11-26"), None)
    assert run.state["closed"][0]["exit_reason"] == "carried_over" and not session.state["open"]
    assert session.a["mother"]["setups"] == []


class HistoryBroker(CandleBroker):
    def __init__(self, rows, **kw):
        super().__init__({}, **kw)
        self.rows, self.asked = rows, []

    def historical_candles(self, k, start, end):
        self.asked.append((k, start, end))
        if isinstance(self.rows, Exception):
            raise self.rows
        return self.rows


def history_rows(day="2026-11-24", minutes=375, base=25500.0):
    out = []
    for i in range(minutes):
        stamp = (at("09:15", day=day) + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:00+05:30")
        out.append([stamp, base, base + 4, base - 4, base, 0, 0])
    return out[::-1]


def test_earlier_days_give_the_average_candle_and_the_ema_before_the_open():
    algos._PRIOR_CACHE.clear()
    broker = HistoryBroker(history_rows())
    run = Run("mother", broker=broker, min_break_atr=1.2, ema_exit=20)
    assert m(run)["prior"]["ranges"] == [8.0] * 14 and m(run)["prior"]["ema"] == pytest.approx(25500.0)
    start, end = broker.asked[0][1:]
    assert end == "2026-11-24" and start < end, "only days before today"
    Run("mother", broker=broker, min_break_atr=1.2, ema_exit=20)
    assert len(broker.asked) == 1, "models on the same instrument share one download"


def test_failed_history_is_logged_retried_and_only_blocks_the_strength_filter():
    algos._PRIOR_CACHE.clear()
    broker = HistoryBroker(BrokerError("busy"))
    run = Run("mother", broker=broker, min_break_atr=0.1)
    assert any("busy" in t for t in run.events("history"))
    end = five(run, "09:15", BEAR)
    run.chain(end - timedelta(seconds=5), BASE + 89)
    price(run, "09:35", 87.0)
    assert not run.state["open"]
    broker.rows = history_rows()
    run.session.advance(at("09:37"))
    assert m(run)["prior"] is not None
    algos._PRIOR_CACHE.clear()
    broker = HistoryBroker(BrokerError("busy"))
    run, now = ready()
    assert not broker.asked and price(run, now, 87.9) and run.state["open"], "a model without the filter needs no history"


def test_missing_minutes_break_the_setup():
    run = Run("mother")
    five(run, "09:15", BEAR[:2])
    five(run, "09:30", BEAR[2:])                                              # 09:25-09:29 never ticked
    run.chain(at("09:39", 55), BASE + 89)
    price(run, "09:40", 87.0)
    assert not run.state["open"] and not setups(run)


def test_candle_closes_on_time_even_without_a_tick_in_its_last_minute():
    run = Run("mother")
    end = five(run, "09:15", BEAR[:3])
    for i, px in enumerate((97, 99, 93, 88)):
        run.tick(end + timedelta(minutes=i, seconds=20), "IDX", BASE + px)
    run.session.advance(at("09:34", 59))
    assert not setups(run), "the candle is not finished before 09:35"
    run.session.advance(at("09:35", 0))
    assert [s["t"] for s in setups(run, "waiting")] == ["09:30"]


def test_ticks_outside_the_session_build_no_candles():
    run = Run("mother")
    price(run, "09:10", 50.0)
    assert run.a["forming"] is None


def test_restart_without_candles_does_not_trade_a_break_it_did_not_see():
    run, now = ready()
    assert setups(run, "waiting")
    broker = CandleBroker(error="server busy")
    again = Run("mother", start="09:37", state=run.state, broker=broker, stale_quote_sec=30)
    again.chain(at("09:37", 1), BASE + 85)
    price(again, "09:37", 85.0, 2)
    assert not again.state["open"], "it waits for the candles of the minutes it did not see"
    for hhmm in ("09:37", "09:38", "09:39"):                               # ticks go on; both loads of the candles fail
        for second in (16, 46):
            price(again, hhmm, 85.0, second)
    assert not again.state["open"] and setups(again, "missed")


def test_feed_lost_keeps_the_position_and_the_next_setup_still_works():
    run, now = ready(target_r=50)
    price(run, now, 87.9)
    run.session.advance(at(now, 20))
    assert run.state["open"] and not run.state["closed"]
    run.session.square_off(at(now, 21))
    moment = five(run, "09:45", BULL)
    run.chain(moment - timedelta(seconds=5), BASE + 113)
    run.session.advance(moment)
    price(run, moment.strftime("%H:%M"), 115.1)
    assert run.state["open"][0]["side"] == "CE"


def test_manual_square_off_keeps_the_model_running():
    run, now = ready(target_r=50)
    price(run, now, 87.9)
    assert run.session.square_off(at(now, 5))
    price(run, now, 87.0, 6)
    assert not run.state["open"] and not run.a["halted"], "the same setup is not traded twice"


def test_bad_ticks_and_unknown_instruments_are_ignored():
    run, now = ready()
    run.session.on_tick(at(now, 1), "IDX", 0.0)
    run.session.on_tick(at(now, 1), "IDX", -5.0)
    run.session.on_tick(at(now, 1), "OTHER", 25000.0)
    assert not run.state["open"] and setups(run, "waiting")


def test_a_strike_outside_the_chain_is_not_traded():
    run, now = ready(itm_strikes=10)
    run.session.info = {**run.session.info, "strikes": [k for k in STRIKES if 25500 <= k <= 25700]}
    price(run, now, 87.0)
    assert not run.state["open"] and setups(run, "skipped")


# ------------------------------------------------------------------------------------------------ settings, page, crude
def test_validation_and_segment_defaults():
    p = algos.validate("mother", {}, "NSE_FO")
    assert (p["candle_min"], p["break_by"], p["target_r"], p["itm_strikes"], p["entry_end"], p["square_off"]) == (5, 4, 1.0, 0, "14:59", "15:15")
    c = algos.validate("mother", {}, "MCX_FO")
    assert (c["entry_end"], c["square_off"], c["stt_sell_pct"], c["volume_in_quantity"], c["feed_lost_sec"]) == ("22:30", "23:15", 0.05, False, 60.0)
    for bad in ({"break_by": 2}, {"target_r": 0}, {"stop_basis": "x"}, {"profit_lock_at": 100, "profit_lock_keep": 200}, {"profit_lock_keep": 10}, {"min_break_pct": -1}, {"atr_candles": 1}):
        with pytest.raises(SpecError):
            algos.validate("mother", bad, "NSE_FO")


def test_exchange_quantities_in_lots_are_compared_with_lots():
    run, now = ready(volume_in_quantity=False)
    for q in run.quotes.values():
        if "ask_qty" in q:
            q["ask_qty"] = 2                                                  # MCX: two lots offered, one wanted
    price(run, now, 87.9)
    assert run.state["open"]


def test_created_over_the_api(workspace, monkeypatch):
    from fastapi.testclient import TestClient

    import app.main as main
    from app import paper
    from test_feed_subscriptions import Broker
    monkeypatch.setattr(algos, "resolve_day", lambda plan, today: fake_info())
    monkeypatch.setattr(algos.instrument_file, "contracts", lambda *a, **k: {"rows": [], "expiries": ["2026-12-01"]})
    broker = Broker()
    manager = paper.ForwardManager(broker_factory=lambda name: broker, clock=lambda: at("09:20"))
    monkeypatch.setattr(main, "manager", manager)
    monkeypatch.setattr(main.secure_store, "describe", lambda name: {"id": name, "configured": True})
    with TestClient(main.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as http:
        listed = {a["id"]: a for a in http.get("/api/algos?segment=MCX_FO").json()}
        assert next(p for p in listed["mother"]["params"] if p["key"] == "square_off")["default"] == "23:15"
        body = {"algo": "mother", "segment": "NSE_FO", "underlying": "NIFTY", "broker": "upstox"}
        assert http.post("/api/forward/algo", json={**body, "params": {"break_by": 2}}).status_code == 422
        made = [http.post("/api/forward/algo", json={**body, "params": {"target_r": r}, "name": f"MC {r}"}) for r in (1, 3)]
        assert all(x.status_code == 200 for x in made), made[0].text
        manager.pump()
        for x, r in zip(made, (1, 3)):
            detail = http.get(f"/api/forward/{x.json()['id']}").json()
            assert detail["algo"]["mother"]["rules"].endswith(f"target 1:{r}") and detail["algo"]["mother"]["setups"] == []
            assert http.put(f"/api/forward/{x.json()['id']}/params", json={"params": {"profit_book": 600}}).status_code == 200
            assert http.get(f"/api/forward/{x.json()['id']}/report.xlsx").status_code == 200


def test_view_shape_and_chain_show_the_setup():
    run, now = ready(itm_strikes=1)
    v = algos.view(run.plan, run.state)
    assert v["mother"]["setups"][-1]["status"] == "waiting" and v["mother"]["rules"]
    before = algos.live_shape(run.state)
    price(run, now, 87.9)
    assert algos.live_shape(run.state) != before
    chain = run.session.live_chain(at(now, 5))
    picks = {(r["strike"], k) for r in chain["rows"] for k in ("CE", "PE") if r.get(k, {}).get("itm_pick")}
    assert len(picks) == 2
    assert algos.live_status(run.plan, run.state)["exit_plan"]["stop_ref"] == 25599.0
    algo = next(a for a in algos.describe("NSE_FO") if a["id"] == "mother")
    assert algo["label"] == "Mother candle breakout" and all(p["label"] for p in algo["params"])


def test_exit_settings_change_while_running():
    run, now = ready()
    price(run, now, 87.9)
    run.session.update_params({"profit_book": 300, "target_r": 2.0}, at(now, 5))
    assert run.state["open"][0]["exit_plan"]["profit_price"]
    with pytest.raises(SpecError):
        run.session.update_params({"break_by": 6}, at(now, 6))


def test_state_is_json_and_models_do_not_share_state():
    import json
    run, now = ready()
    price(run, now, 87.9)
    other, _ = ready()
    json.dumps(run.state)
    assert not other.state["open"] and run.plan["params"] is not other.plan["params"]


def test_old_orb_and_scalper_sessions_are_unchanged():
    assert Run("orb").a["mother"] is None and Run("scalper").a["mother"] is None


# ------------------------------------------------------------------------------------------------ backtest
def bt_day(rows, after, day="2026-11-25", expiry="2026-12-01"):
    minutes = as_minutes(rows) + as_minutes(after, start=(at("09:15") + timedelta(minutes=5 * len(rows))).strftime("%H:%M"))
    g = lambda f: np.array([c[f] for c in minutes])
    n = len(minutes)
    opts = {}
    for k in (25500.0, 25550.0, 25600.0, 25650.0, 25700.0):
        for t in ("CE", "PE"):
            d = 1 if t == "CE" else -1
            px = np.maximum(120 + d * 0.5 * (g("c") - 25600) - d * 0.5 * (k - 25600), 1.0)
            opts[(k, t)] = {"o": px, "h": px, "l": px, "c": px, "v": np.ones(n), "oi": np.ones(n), "key": f"{k}{t}"}
    t = np.array([c["t"] for c in minutes])
    return {"day": day, "expiry": expiry, "nearest": expiry, "dte": 4, "t": t, "m": np.array([int(x[:2]) * 60 + int(x[3:]) for x in t]), "so": g("o"), "sh": g("h"), "sl": g("l"), "sc": g("c"),
            "fo": g("o"), "fh": g("h"), "fl": g("l"), "fc": g("c"), "fv": np.ones(n), "options": opts, "strikes": sorted({k for k, _ in opts}), "units": 65.0, "step": 50.0, "segment": "NSE_FO"}


def test_backtest_takes_the_bearish_example_to_its_target():
    trades, note, prior = algo_backtest.mother_day(bt_day(BEAR, [(89, 89, 85, 86), (86, 86, 70, 71), (71, 72, 69, 70)]), rules(), 0.0, None)
    assert len(trades) == 1 and (trades[0]["side"], trades[0]["reason"], trades[0]["stop_ref"], trades[0]["target_ref"]) == ("PE", "target", 25599.0, 25577.0)
    assert len(prior["ranges"]) == 7


def test_backtest_stop_expiry_and_filters():
    day = bt_day(BEAR, [(89, 89, 85, 86), (86, 101, 86, 100), (100, 101, 99, 100)])
    assert algo_backtest.mother_day(day, rules(), 0.0, None)[0][0]["reason"] == "stop"
    assert algo_backtest.mother_day(day, rules(min_break_pct=1), 0.0, None)[0] == []
    assert algo_backtest.mother_day(day, rules(entry_start="11:00"), 0.0, None)[0] == []
    late = bt_day(BEAR, [(89, 95, 88, 92), (92, 93, 80, 81), (81, 82, 79, 80)])
    assert algo_backtest.mother_day(late, rules(), 0.0, None)[0] == []


def test_backtest_matches_the_live_algo_on_the_same_prices():
    rng = np.random.default_rng(5)
    for trial in range(3):
        px = 100 + np.cumsum(rng.normal(0, 2.5, 376))
        rows = [(px[5 * i], max(px[5 * i:5 * i + 6]), min(px[5 * i:5 * i + 6]), px[5 * i + 5]) for i in range(60)]
        day = bt_day(rows, [])
        p = rules(capital=10_000_000, max_trades=50, daily_loss=10_000_000, loss_cap=0, max_spread_pct=50, target_r=1.5, feed_lost_sec=600, stale_quote_sec=600)
        made, _, _ = algo_backtest.mother_day(day, p, 0.0, None)
        run = Run("mother", **p)
        for i in range(len(day["t"])):
            moment = at(day["t"][i])
            o, h, l, c = (day[f][i] for f in ("so", "sh", "sl", "sc"))
            for k, q in day["options"].items():
                run.tick(moment, key(*k), float(q["c"][i]), bid=float(q["c"][i]), ask=float(q["c"][i]) + 0.05, ask_qty=1e6)
            path = [o, l if c >= o else h, h if c >= o else l, c]
            for s in range(1, 58):                                            # a tick every second through the minute's path
                at_, part = divmod((s - 1) * 3 / 56, 1)
                a, b = path[int(at_)], path[min(int(at_) + 1, 3)]
                run.tick(moment + timedelta(seconds=s), "IDX", float(a + (b - a) * part))
        live = [(x["side"], x["fill_ts"][11:16], x["exit_reason"]) for x in run.state["closed"]]
        back = [(x["side"], str(x["entry_time"]), x["reason"]) for x in made if x["reason"] != "day_end"]
        assert len(back) >= 2, "the random day has setups"
        assert live == back, (trial, live, back)


# ------------------------------------------------------------------------------------------------ PC off or asleep, back the same day
def option_minutes(closes):
    """The same one-minute put candles for every strike: {hh:mm: close}."""
    rows = [candle(t, c - 1, c + 1, c - 1, c) for t, c in sorted(closes.items())]
    return {key(k, "PE"): rows for k in STRIKES}


AFTER = {"09:35": (89.5, 90, 86, 87), "09:36": (87, 88, 85, 86), "09:37": (86, 87, 84, 85), "09:38": (85, 86, 84, 85), "09:39": (85, 86, 84, 85)}
PUTS = {"09:34": 110.0, "09:35": 120.0, "09:36": 125.0, "09:37": 140.0, "09:38": 130.0, "09:39": 131.0}


def market(after=AFTER, puts=PUTS):
    rows = as_minutes(BEAR) + [candle(t, *(BASE + x for x in v)) for t, v in sorted(after.items())]
    return {"IDX": rows, "FUT": [], **option_minutes(puts)}


def shut_down_and_back(after=AFTER, puts=PUTS, back="09:40"):
    """Running from 09:14 with ticks till 09:24, then the PC is shut down; the app starts again at `back`."""
    run = Run("mother", start="09:14")
    five(run, "09:15", BEAR[:2])
    return Run("mother", start=back, state=run.state, broker=CandleBroker(market(after, puts)))


def test_a_setup_that_broke_while_the_pc_was_off_is_taken_from_the_candles():
    again = shut_down_and_back()
    assert setups(again, "traded") and not setups(again, "missed")
    position = again.state["open"][0]
    leg = position["legs"][0]
    assert leg["type"] == "PE" and leg["entry"] == 120.0, "the option's close in the minute the level broke"
    assert position["fill_ts"].startswith(f"{DAY}T09:35") and leg["filled_at"] == "candle"
    plan = position["exit_plan"]
    assert (plan["entry_ref"], plan["stop_ref"], plan["target_ref"]) == (BASE + 88, BASE + 99, BASE + 77)
    assert any("app was not running" in t for t in again.events("entry"))


def test_its_target_reached_while_the_pc_was_off_is_booked_at_that_minute():
    after = {**AFTER, "09:37": (86, 87, 76, 78)}
    again = shut_down_and_back(after)
    assert not again.state["open"]
    trade = again.state["closed"][0]
    assert trade["exit_reason"] == "target" and trade["legs"][0]["exit"] == 140.0 and trade["exit_ts"] == f"{DAY}T09:37:59"


def test_its_stop_reached_while_the_pc_was_off_is_booked_at_that_minute():
    after = {**AFTER, "09:38": (85, 100, 84, 99)}
    again = shut_down_and_back(after)
    trade = again.state["closed"][0]
    assert trade["exit_reason"] == "stop" and trade["legs"][0]["exit"] == 130.0 and trade["exit_ts"] == f"{DAY}T09:38:59"


def test_a_minute_that_opens_beyond_the_level_buys_at_that_minutes_open():
    after = {**AFTER, "09:35": (86, 87, 85, 86)}
    again = shut_down_and_back(after)
    plan = again.state["open"][0]["exit_plan"]
    assert plan["entry_ref"] == BASE + 86 and again.state["open"][0]["legs"][0]["entry"] == 119.0, "the put's open: close 120 less 1"


def test_back_the_same_day_does_not_take_it_twice():
    again = shut_down_and_back()
    data = again.session._broker.data
    third = Run("mother", start="09:41", state=again.state, broker=CandleBroker(data))
    assert len(third.state["open"]) + len(third.state["closed"]) == 1


def test_the_pc_waking_from_sleep_takes_the_setup_from_the_candles():
    run = Run("mother", start="09:14", broker=CandleBroker(market()))
    five(run, "09:15", BEAR[:3])                                          # asleep from 09:30 to 09:40
    run.tick(at("09:40", 5), "IDX", BASE + 85)
    assert setups(run, "traded") and run.state["open"][0]["legs"][0]["entry"] == 120.0


def test_first_start_of_the_day_after_the_break_still_does_not_take_it():
    again = Run("mother", start="09:40", broker=CandleBroker(market()))
    assert setups(again, "missed") and not again.state["open"]


def test_a_reload_left_from_before_a_start_does_not_cut_its_catch_up_short():
    run = Run("mother", start="09:14")
    five(run, "09:15", BEAR[:2])
    run.session._repair = {"at": at("09:25"), "minute": "09:25", "left": 1}       # still pending when it is started again
    run.session.prepare_day(at("09:40"), CandleBroker(market()))
    assert setups(run, "traded") and run.state["open"][0]["legs"][0]["entry"] == 120.0


# ------------------------------------------------------------------------------------------------ premium lock ladder, no target, fresh start
LADDER = {"lock_ladder": "6.5:0, 10:6.5", "target_off": True}


def option_tick(run, hhmm, second, leg, value):
    run.tick(at(hhmm, second), leg["key"], value, bid=value, ask=round(value + 0.5, 2))


def test_lock_ladder_steps_up_and_sells_when_the_premium_falls_back():
    run, now = ready(BULL, **LADDER)
    price(run, now, 115.1)
    position = run.state["open"][0]
    leg, plan = position["legs"][0], position["exit_plan"]
    fill = leg["entry"]
    assert plan["target_ref"] is None and plan["ladder_lock"] is None
    option_tick(run, now, 10, leg, fill + 6.6)
    assert plan["ladder_lock"] == pytest.approx(fill), "+6.5 reached: the lock is the entry price"
    price(run, now, 130.0, 12)
    assert run.state["open"], "no fixed target: far beyond the old 1:1 target it keeps running"
    option_tick(run, now, 14, leg, fill + 10.2)
    assert plan["ladder_lock"] == pytest.approx(fill + 6.5)
    option_tick(run, now, 16, leg, fill + 7.0)
    assert run.state["open"]
    option_tick(run, now, 18, leg, fill + 6.4)
    trade = run.state["closed"][0]
    assert trade["exit_reason"] == "ladder_lock" and trade["legs"][0]["exit"] == pytest.approx(fill + 6.4)
    assert any("+6.5" in t for t in run.events("lock")) and any("+10" in t for t in run.events("lock"))


def test_lock_ladder_at_entry_exits_at_cost_and_the_stop_still_works():
    run, now = ready(BULL, **LADDER)
    price(run, now, 115.1)
    leg = run.state["open"][0]["legs"][0]
    fill = leg["entry"]
    option_tick(run, now, 10, leg, fill + 6.5)
    option_tick(run, now, 12, leg, fill - 0.05)
    assert run.state["closed"][0]["exit_reason"] == "ladder_lock"
    other, later = ready(BULL, **LADDER)
    price(other, later, 115.1)
    price(other, later, 106.0, 20)
    assert other.state["closed"][0]["exit_reason"] == "stop", "before +6.5 the stop loss of the model stays"


def test_lock_ladder_validation():
    p = rules(lock_ladder="10:6.5; 6.5:0")
    assert p["lock_ladder"] == [[6.5, 0.0], [10.0, 6.5]]
    assert rules()["lock_ladder"] == [] and rules()["target_off"] is False
    for bad in ("6.5", "5:6", "x:1", "6.5:0, 6.5:1", "-1:0"):
        with pytest.raises(SpecError):
            rules(lock_ladder=bad)
    assert algos.validate("rss", {"lock_ladder": "6.5:0"}, "MCX_FO")["lock_ladder"] == [[6.5, 0.0]]
    assert algos.validate("scalper", {"lock_ladder": "6.5:0", "target_off": True}, "MCX_FO")["target_off"] is True


def test_rules_text_shows_the_ladder_instead_of_the_target():
    text = algos.mother_rules_text(rules(**LADDER))
    assert "no fixed target" in text and "+6.5 lock entry" in text and "+10 lock +6.5" in text and "target 1:" not in text


def test_fresh_start_loads_no_candles_from_before_the_start():
    broker = CandleBroker({"IDX": as_minutes(BEAR) + [candle("09:35", 25589, 25592, 25588.5, 25590)], "FUT": []})
    run = Run("mother", start="09:36", broker=broker, no_backfill=True)
    run.chain(at("09:36", 1), BASE + 90)
    assert not run.a["candles"] and not setups(run), "nothing from before 09:36"
    assert any("fresh" in t for t in run.events("backfill"))
    again = Run("mother", start="09:50", state=run.state, broker=CandleBroker({"IDX": as_minutes(BEAR) + as_minutes(BULL, start="09:35"), "FUT": []}), no_backfill=True)
    assert again.a["candles"] and min(c["t"] for c in again.a["candles"]) >= "09:36", "after a restart only the test's own minutes come back"


def test_stop_for_the_day_after_the_set_number_of_losing_trades():
    run, now = ready(BULL, max_losses=2, max_trades=10)
    moment = at(now, 30)
    loss = {"exit_ts": f"{DAY}T09:20:00", "net_pnl": -150.0}
    run.state["closed"] += [dict(loss), {"exit_ts": f"{DAY}T09:25:00", "net_pnl": 90.0}, {"exit_ts": "2026-01-02T10:00:00", "net_pnl": -500.0}]
    assert run.session._can_enter(moment) == (True, ""), "one loss today; the win and yesterday's loss do not count"
    run.state["closed"].append(dict(loss))
    ok, why = run.session._can_enter(moment)
    assert not ok and why == "2 losing trades today" and run.a["machine"] == "HALTED"
    assert rules()["max_losses"] == 0 and algos.validate("scalper", {"max_losses": 2}, "MCX_FO")["max_losses"] == 2


def test_raising_the_losing_trade_limit_lets_a_halted_day_trade_again():
    run, now = ready(BULL, max_losses=1)
    run.state["closed"].append({"exit_ts": f"{DAY}T09:20:00", "net_pnl": -150.0})
    run.session._can_enter(at(now, 30))
    assert run.a["machine"] == "HALTED"
    run.session.update_params({"max_losses": 2}, at(now, 40))
    assert run.a["halted"] == "" and run.session._can_enter(at(now, 41))[0]


def test_algo_view_lists_every_setting_with_its_label():
    run, _ = ready(BULL, lock_ladder="6.5:0, 10:6.5", target_off=True)
    shown = {label: value for _, label, value in algos.view(run.plan, run.state)["settings"]}
    assert shown["Candle (minutes)"] == "5" and shown["No fixed target: run until the stop, a ladder lock or square-off"] == "Yes"
    assert shown[next(k for k in shown if k.startswith("Premium lock ladder"))] == "6.5:0, 10:6.5"
    assert shown["Entries from (blank = market open)"] == "–"

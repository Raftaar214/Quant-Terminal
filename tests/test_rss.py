"""RSS inside candle zone (the "Multi Inside Candle Zone" Pine script): the zone rules, the live paper algo and its backtest.
Every price here is synthetic. No order is ever sent to a broker."""
from __future__ import annotations

from app import algo_backtest, algos, mother
from test_algos import Run, key
from test_mother import BASE, bars, bt_day, five, price, setups

# (open, high, low, close) added to BASE. Zone = the mother candle's body 100-110.
MOTHER = (100, 112, 88, 110)
INSIDE = [(102, 111, 95, 108), (107, 113, 99, 103), (104, 109, 96, 101)]       # bodies inside 100-110, wicks may poke out
UP = (102, 118, 101, 116)                                                     # body closes above 110: buy a call
DOWN = (104, 105, 90, 92)                                                     # body closes below 100: buy a put


def rules(**over):
    return algos.validate("rss", over, "NSE_FO")


def test_three_inside_candles_then_a_close_above_buys_a_call_with_the_stop_at_the_zone_bottom():
    s = mother.find_zone_setup(bars(MOTHER, *INSIDE, UP), 4, rules(), [])
    assert (s["side"], s["mother_high"], s["mother_low"], s["level"], s["stop"], s["opposite"]) == ("CE", 110, 100, 110, 100, 100)
    assert (s["t"], s["mother_t"], s["number"], s["ok"]) == ("09:35", "09:15", 4, True)


def test_close_below_the_zone_buys_a_put_with_the_stop_at_the_zone_top():
    s = mother.find_zone_setup(bars(MOTHER, *INSIDE, DOWN), 4, rules(), [])
    assert (s["side"], s["level"], s["stop"]) == ("PE", 100, 110)


def test_two_inside_candles_are_not_a_zone():
    assert mother.find_zone_setup(bars(MOTHER, *INSIDE[:2], UP), 3, rules(), []) is None


def test_the_minimum_inside_candles_is_a_setting():
    assert mother.find_zone_setup(bars(MOTHER, *INSIDE[:2], UP), 3, rules(min_inside=2), [])["side"] == "CE"


def test_an_inside_candle_is_no_setup():
    assert all(mother.find_zone_setup(bars(MOTHER, *INSIDE), i, rules(), []) is None for i in range(4))


def test_a_body_out_of_the_zone_that_closes_back_inside_is_no_trade_and_starts_a_new_mother():
    out_in = (112, 113, 104, 105)                                             # opens above 110, closes inside
    rows = bars(MOTHER, *INSIDE, out_in, UP)
    assert mother.find_zone_setup(rows, 4, rules(), []) is None
    assert mother.find_zone_setup(rows, 5, rules(), []) is None, "the zone was left: the 116 close is against a new mother"


def test_wick_mode_uses_high_and_low():
    rows = bars(MOTHER, *INSIDE, (102, 118, 101, 116))
    assert mother.find_zone_setup(rows, 4, rules(body_only=False), []) is None, "the second inside candle's 113 high is above 112"
    wide = bars((100, 120, 85, 110), *INSIDE, (102, 125, 101, 121))
    s = mother.find_zone_setup(wide, 4, rules(body_only=False), [])
    assert (s["side"], s["level"], s["stop"]) == ("CE", 120, 85)


def test_touching_the_zone_edge_is_still_inside():
    rows = bars(MOTHER, (100, 111, 95, 110), *INSIDE[1:], UP)
    assert mother.find_zone_setup(rows, 4, rules(), [])["side"] == "CE"


def test_breakout_up_to_three_candles_after_the_box():
    more = INSIDE + [(103, 109, 99, 105), (105, 109, 100, 104)]             # the box forms at the 3rd inside, then 2 more inside
    s = mother.find_zone_setup(bars(MOTHER, *more, UP), 6, rules(), [])
    assert (s["side"], s["number"]) == ("CE", 6)


def test_no_breakout_within_three_candles_of_the_box_leaves_the_mother():
    more = INSIDE + [(103, 109, 99, 105), (105, 109, 100, 104), (104, 108, 101, 106)]
    rows = bars(MOTHER, *more, UP)
    assert mother.find_zone_setup(rows, 7, rules(), []) is None
    assert mother.find_zone_setup(rows, 7, rules(wait_candles=4), [])["side"] == "CE"


def test_after_leaving_a_mother_the_next_candle_is_a_new_mother():
    more = INSIDE + [(103, 109, 99, 105), (105, 109, 100, 104), (104, 108, 101, 106)]
    fresh = [(102, 112, 98, 108), (104, 107, 101, 105), (105, 106, 103, 104), (104, 107, 102, 103), UP]   # new mother body 102-108
    s = mother.find_zone_setup(bars(MOTHER, *more, *fresh), 11, rules(), [])
    assert (s["mother_t"], s["mother_high"], s["mother_low"]) == ("09:50", 108, 102)


def test_the_breakout_candle_is_the_next_mother():
    rows = bars(MOTHER, *INSIDE, UP, (110, 115, 105, 112), (112, 114, 108, 113), (111, 113, 109, 112), (114, 125, 113, 120))
    s = mother.find_zone_setup(rows, 8, rules(), [])
    assert (s["mother_t"], s["mother_high"], s["mother_low"], s["side"]) == ("09:35", 116, 102, "CE")


def test_a_missing_candle_breaks_the_zone():
    rows = bars(MOTHER, *INSIDE, UP)
    rows[2]["n"] = 1                                                          # seen only in part
    assert mother.find_zone_setup(rows, 4, rules(), []) is None


def test_rules_text_names_the_zone():
    text = algos.rss_rules_text(rules(target_r=1.5))
    assert "3+ inside" in text and "body" in text and "target 1:1.5" in text and "within 3 candles" in text


# ------------------------------------------------------------------------------------------------------ live paper algo
def ready_rss(rows, **params):
    params.setdefault("stale_quote_sec", 30)
    run = Run("rss", **params)
    end = five(run, "09:15", rows)
    run.chain(end - timedelta_s(5), BASE + rows[-1][3])
    run.session.advance(end)
    return run, end.strftime("%H:%M")


def timedelta_s(seconds):
    from datetime import timedelta
    return timedelta(seconds=seconds)


def test_live_buys_the_call_on_the_first_tick_after_the_breakout_close():
    run, now = ready_rss([MOTHER, *INSIDE, UP])
    assert setups(run, "waiting") and run.a["mother"]["setups"][0]["number"] == 4
    price(run, now, 115.0)
    position = run.state["open"][0]
    assert position["legs"][0]["label"] == "NIFTY 25600 CE" and position["legs"][0]["entry"] == run.quotes[key(25600, "CE")]["ask"]
    plan = position["exit_plan"]
    assert (plan["entry_ref"], plan["stop_ref"], plan["target_ref"]) == (25615.0, 25600.0, 25630.0)
    assert position["analysis"]["setup"]["kind"] == "inside candle zone breakout"


def test_live_target_ratio_is_a_setting():
    run, now = ready_rss([MOTHER, *INSIDE, UP], target_r=1.5)
    price(run, now, 115.0)
    assert run.state["open"][0]["exit_plan"]["target_ref"] == 25637.5


def test_live_view_shows_the_zone_rules():
    run, now = ready_rss([MOTHER, *INSIDE, UP])
    view = algos.view(run.plan, run.state)
    assert view["mother"]["kind"] == "rss" and "inside" in view["mother"]["rules"] and view["label"] == "RSS inside candle zone"


# ------------------------------------------------------------------------------------------------------ backtest
def test_backtest_takes_the_zone_breakout_to_its_target():
    day = bt_day([MOTHER, *INSIDE, UP], [(116, 117, 114, 116), (116, 132, 115, 131), (131, 132, 130, 131)])
    trades, _, _ = algo_backtest.mother_day(day, rules(), 0.0, None, finder=mother.find_zone_setup)
    assert len(trades) == 1 and (trades[0]["side"], trades[0]["reason"], trades[0]["stop_ref"]) == ("CE", "target", 25600.0)

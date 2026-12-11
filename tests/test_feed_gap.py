"""The feed stops, the PC sleeps or the app restarts with a paper position open: the position is kept, the missed minutes are
checked with the broker's candles, and an exit that was reached is booked at that minute's option price."""
from __future__ import annotations

from datetime import timedelta

import pytest

from test_algos import CandleBroker, Run, at, candle, scalper_entry
from test_mother import BASE, BEAR, as_minutes, price, ready


def flat(hhmm, px):
    return candle(hhmm, px, px, px, px)


def opened(rows, option, stop_at="09:36", **params):
    """A put position filled 09:35:01 at spot 25587.9 (stop 25599, target 25576.8 with 1:1), last tick 09:36:01."""
    broker = CandleBroker({"FUT": []})
    params.setdefault("target_r", 1.0)
    run, now = ready(**params)
    run.session._broker = broker
    price(run, now, 87.9)
    leg = run.state["open"][0]["legs"][0]
    price(run, stop_at, 86.0)
    broker.data["IDX"] = as_minutes(BEAR) + rows
    broker.data[leg["key"]] = option
    return run, broker, leg


def ticking(run, value, seconds):
    """Ticks every five seconds after 09:40:31."""
    for n in range(0, seconds, 5):
        run.tick(at("09:40", 31) + timedelta(seconds=n), "IDX", BASE + value)


INSIDE = [candle("09:35", BASE + 89, BASE + 89, BASE + 86, BASE + 87), candle("09:36", BASE + 87, BASE + 89, BASE + 85, BASE + 86),
          candle("09:37", BASE + 86, BASE + 90, BASE + 84, BASE + 88), candle("09:38", BASE + 88, BASE + 91, BASE + 85, BASE + 86),
          candle("09:39", BASE + 86, BASE + 89, BASE + 84, BASE + 86), candle("09:40", BASE + 86, BASE + 89, BASE + 84, BASE + 86)]
OPTION = [flat(f"09:{m}", 100 + m) for m in range(35, 41)]


def test_feed_stop_keeps_the_position():
    run, _, _ = opened(INSIDE, OPTION)
    run.session.advance(at("09:40", 30))
    assert run.state["open"] and not run.state["closed"]
    assert any("kept" in t for t in run.events("feed"))


def test_nothing_reached_in_the_gap_keeps_it_open_after_the_feed_returns():
    run, broker, _ = opened(INSIDE, OPTION, feed_lost_sec=100)
    run.session.advance(at("09:40", 30))
    run.chain(at("09:40", 35), BASE + 86)
    price(run, "09:40", 86.0, 36)
    broker.data["IDX"].append(flat("09:41", BASE + 86))
    for minute in ("09:41", "09:42", "09:43"):
        run.chain(at(minute, 40), BASE + 86)
        price(run, minute, 86.0, 41)
    assert run.state["open"] and run.a["gap"] is None
    assert any("not reached" in t for t in run.events("feed"))
    price(run, "09:44", 76.5)
    assert run.state["closed"][0]["exit_reason"] == "target", "live ticks manage it again"


@pytest.mark.parametrize("bar, reason", [((86, 88, 76, 80), "target"), ((88, 99.5, 86, 90), "stop"), ((88, 99.5, 76, 90), "stop")])
def test_level_reached_in_the_gap_exits_at_that_minutes_option_price(bar, reason):
    rows = list(INSIDE)
    rows[2] = candle("09:37", *[BASE + x for x in bar])
    run, _, leg = opened(rows, OPTION)
    run.quotes[leg["key"]]["bid"] = leg["entry"] + 30                          # the old bid from before the stop must not be used
    run.session.advance(at("09:40", 30))
    trade = run.state["closed"][0]
    assert trade["exit_reason"] == reason and trade["exit_ts"].endswith("T09:37:59")
    assert trade["legs"][0]["exit"] == pytest.approx(137)
    assert trade["legs"][0]["exit_at"] == "candle"


def test_the_exit_price_is_the_candle_close_less_half_the_spread():
    rows = list(INSIDE)
    rows[2] = candle("09:37", BASE + 86, BASE + 88, BASE + 76, BASE + 80)
    run, _, leg = opened(rows, OPTION)
    run.quotes[leg["key"]].update(bid=100.0, ask=101.0)
    run.session.advance(at("09:40", 30))
    assert run.state["closed"][0]["legs"][0]["exit"] == pytest.approx(136.5)


def test_rest_of_the_minute_the_feed_stopped_in_counts():
    rows = list(INSIDE)
    rows[1] = candle("09:36", BASE + 87, BASE + 88, BASE + 76, BASE + 80)      # target after the last tick at 09:36:01
    run, _, _ = opened(rows, OPTION)
    run.session.advance(at("09:40", 30))
    assert run.state["closed"][0]["exit_reason"] == "target" and run.state["closed"][0]["exit_ts"].endswith("T09:36:59")


def test_breakeven_reached_in_the_gap_moves_the_stop_from_the_next_minute():
    rows = list(INSIDE)
    rows[2] = candle("09:37", BASE + 86, BASE + 88, BASE + 76, BASE + 80)
    rows[3] = candle("09:38", BASE + 80, BASE + 85, BASE + 78, BASE + 84)
    rows[4] = candle("09:39", BASE + 84, BASE + 86, BASE + 80, BASE + 84)
    rows[5] = candle("09:40", BASE + 84, BASE + 86, BASE + 80, BASE + 84)
    run, _, _ = opened(rows, OPTION, target_r=5, trail_breakeven_r=1)
    run.session.advance(at("09:41", 30))
    plan = run.state["open"][0]["exit_plan"]
    assert plan["trailed"] and plan["stop_ref"] == BASE + 87.9
    assert plan["trail_min"] == "09:37"


def test_a_stop_moved_by_live_ticks_is_not_used_for_the_minutes_before():
    rows = list(INSIDE)                                                         # 09:38 rose to 91: above the moved stop, below the old one
    run, broker, _ = opened(rows, OPTION, target_r=5, trail_breakeven_r=1)
    broker.error = "busy"
    run.session.advance(at("09:40", 30))
    ticking(run, 86.0, 120)
    price(run, "09:42", 76.0, 31)
    assert run.state["open"][0]["exit_plan"]["trailed"]
    broker.error = None
    run.session.advance(at("09:42", 50))
    assert run.a["gap"]["through"] == "09:40"
    assert run.state["open"]


def test_a_failed_candle_load_is_tried_again():
    rows = list(INSIDE)
    rows[2] = candle("09:37", BASE + 86, BASE + 88, BASE + 76, BASE + 80)
    run, broker, _ = opened(rows, OPTION)
    broker.error = "could not be reached"
    run.session.advance(at("09:40", 30))
    assert run.state["open"]
    broker.error = None
    run.session.advance(at("09:40", 50))
    assert run.state["closed"][0]["exit_reason"] == "target"


def test_a_live_price_beyond_the_target_waits_for_the_missed_minutes():
    rows = list(INSIDE)
    rows[2] = candle("09:37", BASE + 88, BASE + 99.5, BASE + 86, BASE + 90)    # the stop came first
    run, broker, _ = opened(rows, OPTION)
    broker.error = "could not be reached"
    run.session.advance(at("09:40", 30))
    price(run, "09:40", 76.0, 31)
    assert run.state["open"]
    broker.error = None
    run.session.advance(at("09:40", 50))
    assert run.state["closed"][0]["exit_reason"] == "stop"


def test_without_candles_live_management_resumes():
    run, broker, _ = opened(INSIDE, OPTION)
    broker.error = "could not be reached"
    run.session.advance(at("09:40", 30))
    ticking(run, 86.0, 100)
    price(run, "09:42", 76.0, 12)
    assert run.state["closed"][0]["exit_reason"] == "target"


def test_square_off_time_in_the_gap_uses_that_minutes_price():
    rows = list(INSIDE)
    run, _, leg = opened(rows, OPTION, square_off="09:38", entry_end="09:37")
    run.quotes[leg["key"]].update(bid=10.0, ask=11.0)
    run.session.advance(at("09:40", 30))
    trade = run.state["closed"][0]
    assert trade["exit_reason"] == "square_off" and trade["exit_ts"].endswith("T09:38:00")
    assert trade["legs"][0]["exit"] == pytest.approx(137.5)


def test_premium_floor_in_the_gap():
    option = [flat("09:35", 100), flat("09:36", 100), candle("09:37", 100, 100, 5, 60), flat("09:38", 90), flat("09:39", 90)]
    run, _, leg = opened(INSIDE, option, premium_stop_pct=30)
    floor = run.state["open"][0]["exit_plan"]["premium_stop"]
    run.quotes[leg["key"]].update(bid=100.0, ask=101.0)
    run.session.advance(at("09:40", 30))
    trade = run.state["closed"][0]
    assert trade["exit_reason"] == "premium_stop" and trade["legs"][0]["exit"] == pytest.approx(min(floor, 100) - 0.5)


def test_missed_candles_are_loaded_so_setups_after_the_gap_are_found():
    run, now = ready()
    broker = CandleBroker({"IDX": as_minutes(BEAR) + INSIDE, "FUT": []})
    run.session._broker = broker
    price(run, "09:41", 86.0)
    run.session.advance(at("09:41", 2))
    assert [c["t"] for c in run.a["candles"]][-1] == "09:40"


def test_restart_with_a_position_books_the_gap_price():
    run, now = ready()
    price(run, now, 87.9)
    leg = run.state["open"][0]["legs"][0]
    rows = as_minutes(BEAR) + INSIDE[:1] + [candle("09:36", BASE + 88, BASE + 100, BASE + 87, BASE + 90)]
    again = Run("mother", start="09:38", state=run.state, broker=CandleBroker({"IDX": rows, "FUT": [], leg["key"]: OPTION}))
    again.session.advance(at("09:38", 1))
    assert again.state["closed"][0]["exit_reason"] == "stop" and again.state["closed"][0]["legs"][0]["exit"] == pytest.approx(136, abs=0.5)


def test_scalper_premium_target_in_the_gap():
    run = scalper_entry()
    leg = run.state["open"][0]["legs"][0]
    plan = run.state["open"][0]["exit_plan"]
    option = [flat("09:36", leg["entry"]), candle("09:37", leg["entry"], plan["target"] + 2, leg["entry"], leg["entry"])]
    ref = run.a["keys"]["ref"]
    run.session._broker = CandleBroker({ref: [flat("09:36", 25560), flat("09:37", 25560)]})
    run.session._broker.data[leg["key"]] = option
    run.quotes[leg["key"]].update(bid=leg["entry"], ask=leg["entry"] + 1)
    run.session.advance(at("09:39"))
    trade = run.state["closed"][0]
    assert trade["exit_reason"] in ("target", "time")


def test_the_first_tick_after_the_pc_wakes_cannot_exit_before_the_check():
    rows = list(INSIDE)
    rows[2] = candle("09:37", BASE + 88, BASE + 99.5, BASE + 86, BASE + 90)    # the stop was reached while the PC slept
    run, _, _ = opened(rows, OPTION)
    run.quotes["IDX"].update(ltp=BASE + 76.0)
    run.session.on_tick(at("09:40", 30), "IDX", BASE + 76.0)                   # the tick comes before any time-based work ran
    assert run.state["open"]
    run.session.advance(at("09:40", 30))
    assert run.state["closed"][0]["exit_reason"] == "stop" and run.state["closed"][0]["exit_ts"].endswith("09:37:59")


def test_a_second_feed_stop_during_the_check_is_covered_too():
    run, broker, _ = opened(INSIDE, OPTION, feed_lost_sec=100)
    run.session.advance(at("09:40", 30))
    price(run, "09:40", 86.0, 36)
    broker.data["IDX"] += [candle("09:41", BASE + 86, BASE + 88, BASE + 85, BASE + 86), candle("09:42", BASE + 86, BASE + 88, BASE + 76, BASE + 80)]
    run.session.advance(at("09:44", 30))
    assert run.state["closed"][0]["exit_reason"] == "target" and run.state["closed"][0]["exit_ts"].endswith("09:42:59")


def test_a_long_internet_outage_is_still_checked_afterwards():
    rows = list(INSIDE)
    rows[2] = candle("09:37", BASE + 86, BASE + 88, BASE + 76, BASE + 80)
    run, broker, _ = opened(rows, OPTION)
    broker.error = "could not be reached"
    for n in range(0, 1200, 5):
        run.session.advance(at("09:37") + timedelta(seconds=n))
    assert run.state["open"] and len(run.events("feed")) < 6
    broker.error = None
    price(run, "09:57", 86.0)
    assert run.state["closed"][0]["exit_reason"] == "target" and run.state["closed"][0]["exit_ts"].endswith("09:37:59")


# ------------------------------------------------------------------------------------------------ off until the next day
class DayBroker(CandleBroker):
    """Gives the earlier day's candles from its history."""
    def historical_candles(self, k, start, end):
        if self.error:
            from app.brokers.base import BrokerError
            raise BrokerError(self.error)
        return [[f"2026-11-25T{c['t']}:00+05:30", c["o"], c["h"], c["l"], c["c"], 0, 0] for c in reversed(self.data.get(k, []))] if start <= "2026-11-25" <= end else []


def next_day(rows, option, error=None, **params):
    from app import algos
    from test_algos import RATES
    run, _, leg = opened(rows, option, **params)
    session = run.attach(algos.AlgoSession(run.plan, RATES, run.state))
    broker = DayBroker({"IDX": as_minutes(BEAR) + rows, leg["key"]: option})
    broker.error = error
    run.quotes.clear()
    session.prepare_day(at("09:14", day="2026-11-26"), broker)
    return session


def test_off_until_the_next_day_books_the_target_of_that_day():
    rows = list(INSIDE)
    rows[2] = candle("09:37", BASE + 86, BASE + 88, BASE + 76, BASE + 80)
    session = next_day(rows, OPTION)
    trade = session.state["closed"][0]
    assert not session.state["open"] and (trade["exit_reason"], trade["exit_ts"]) == ("target", "2026-11-25T09:37:59")
    assert trade["legs"][0]["exit"] == pytest.approx(137) and session.state["daily"]["2026-11-25"] == pytest.approx(trade["net_pnl"], abs=0.02)
    assert session.state["realized_today"] == 0 and session.a["day"] == "2026-11-26" and not session.a["halted"]


def test_off_until_the_next_day_squares_off_at_that_days_time():
    session = next_day(INSIDE, OPTION, square_off="09:39", entry_end="09:38")
    trade = session.state["closed"][0]
    assert (trade["exit_reason"], trade["exit_ts"], trade["legs"][0]["exit"]) == ("square_off", "2026-11-25T09:39:00", pytest.approx(139))


def test_off_until_the_next_day_without_candles_closes_at_the_last_price():
    session = next_day(INSIDE, OPTION, error="busy")
    assert session.state["closed"][0]["exit_reason"] == "carried_over" and not session.state["open"]


def test_lock_ladder_steps_reached_in_the_gap_and_the_fall_back_after_them():
    run, broker, leg = opened(INSIDE, OPTION, target_off=True, lock_ladder="6.5:0, 10:6.5")
    fill = leg["entry"]
    run.quotes[leg["key"]].update(bid=fill, ask=fill)                           # no spread: the candle price is the sale price
    broker.data[leg["key"]] = [flat("09:36", fill + 1), candle("09:37", fill + 2, fill + 11, fill + 2, fill + 9),
                               candle("09:38", fill + 9, fill + 9, fill + 5, fill + 6), flat("09:39", fill + 6), flat("09:40", fill + 6)]
    run.session.advance(at("09:40", 30))
    trade = run.state["closed"][0]
    assert trade["exit_reason"] == "ladder_lock" and trade["exit_ts"].endswith("T09:38:59")
    assert trade["legs"][0]["exit"] == pytest.approx(fill + 6.5), "+10 was reached at 09:37, so the lock was +6.5 when it fell back at 09:38"


def test_lock_ladder_armed_in_the_gap_minute_itself_does_not_sell_in_that_minute():
    run, broker, leg = opened(INSIDE, OPTION, target_off=True, lock_ladder="6.5:0")
    fill = leg["entry"]
    run.quotes[leg["key"]].update(bid=fill, ask=fill)
    broker.data[leg["key"]] = [flat("09:36", fill + 1), candle("09:37", fill, fill + 7, fill - 1, fill + 6)] + [flat(f"09:{m}", fill + 6) for m in (38, 39, 40)]
    run.session.advance(at("09:40", 30))
    assert run.state["open"] and run.state["open"][0]["exit_plan"]["ladder_lock"] == pytest.approx(fill), "which came first inside 09:37 is not known"

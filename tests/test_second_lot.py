"""Mother candle: a second lot while one trade is open, when the setting allows it and the capital left covers the premium."""
from __future__ import annotations

import json

import pytest

from app import algo_backtest, algos
from app.strategy_spec import SpecError
from test_algos import CandleBroker, RATES, Run, at, candle
from test_mother import BASE, BULL, as_minutes, bt_day, five, price, ready, rules

NEXT = [(115, 130, 113, 128), (126, 129, 118, 122), (122, 128, 117, 121), (121, 133, 119, 131.5)]          # buy above 133, stop 119


def two(**params):
    params = {"target_r": 20, "feed_lost_sec": 600, "max_open": 2, "max_trades": 10, "capital": 100000, "daily_loss": 100000, **params}
    run, now = ready(BULL, **params)
    price(run, now, 115.1)
    moment = five(run, now, NEXT)
    run.chain(moment, BASE + 131.5)
    price(run, moment.strftime("%H:%M"), 134.0)
    return run, moment.strftime("%H:%M")


def test_default_is_one_trade_at_a_time_and_old_models_still_run():
    assert rules()["max_open"] == 1
    run, _ = two(max_open=1)
    assert len(run.state["open"]) == 1 and any("a position is open" in t for t in run.events("skip"))
    run, now = ready(BULL)
    run.session.p.pop("max_open")
    price(run, now, 115.1)
    assert len(run.state["open"]) == 1 and "positions at once" not in algos.mother_rules_text(run.session.p)


def test_second_lot_is_taken_when_capital_covers_it():
    run, _ = two()
    assert [p["exit_plan"]["entry_ref"] for p in run.state["open"]] == [BASE + 115.1, BASE + 134.0]
    assert run.a["machine"] == "OPEN" and "positions at once" in algos.mother_rules_text(run.session.p)


def test_second_lot_needs_the_capital_left_after_the_first():
    one, _ = two()
    first, second = (p["legs"][0] for p in one.state["open"])
    run, _ = two(capital=round(first["entry"] * first["qty"] + second["entry"] * second["qty"] - 50))
    assert len(run.state["open"]) == 1 and any("Capital" in t for t in run.events("skip"))


def test_a_third_trade_is_not_taken():
    run, now = two()
    run.session.state["open"].append(dict(run.state["open"][0], id=99))
    assert run.session._can_enter(at(now, 30)) == (False, "2 positions are open") or "open" in run.session._can_enter(at(now, 30))[1]


def test_each_trade_has_its_own_stop_and_the_other_stays_open():
    run, now = two()
    price(run, now, 118.9, 5)                                  # the second trade's stop is 119, the first one's is 106
    assert [p["exit_plan"]["entry_ref"] for p in run.state["open"]] == [BASE + 115.1]
    assert run.state["closed"][0]["exit_reason"] == "stop" and run.a["machine"] == "OPEN"
    price(run, now, 105.9, 8)
    assert not run.state["open"] and len(run.state["closed"]) == 2 and run.a["machine"] == "IDLE"


def test_both_can_exit_on_the_same_tick():
    run, now = two()
    price(run, now, 105.0, 5)
    assert not run.state["open"] and len(run.state["closed"]) == 2


def test_daily_loss_closes_both():
    run, now = two(daily_loss=3000)
    assert len(run.state["open"]) == 2
    for p in run.state["open"]:
        k = p["legs"][0]["key"]
        run.quotes[k].update(bid=max(run.quotes[k]["bid"] - 60, 1))
    run.tick(at(now, 5), run.state["open"][0]["legs"][0]["key"], 50.0)
    assert not run.state["open"] and {c["exit_reason"] for c in run.state["closed"]} == {"daily_loss"} and run.a["halted"]


def test_square_off_and_kill_switch_close_both():
    run, _ = two()
    run.session.advance(at("15:16"))
    assert not run.state["open"] and len(run.state["closed"]) == 2
    run, now = two()
    run.session.halt(at(now, 10))
    assert not run.state["open"] and run.a["machine"] == "HALTED"


def test_feed_stop_checks_both_positions():
    run, now = two(feed_lost_sec=10)
    legs = [p["legs"][0] for p in run.state["open"]]
    broker = CandleBroker({"IDX": [candle("09:55", BASE + 133, BASE + 135, BASE + 130, BASE + 134), candle("09:56", BASE + 130, BASE + 132, BASE + 118, BASE + 120),
                                   candle("09:57", BASE + 120, BASE + 121, BASE + 112, BASE + 115)], "FUT": []})
    for leg in legs:
        broker.data[leg["key"]] = [candle("09:56", 100, 100, 100, 100), candle("09:57", 90, 90, 90, 90)]
    run.session._broker = broker
    assert now == "09:55"
    run.session.advance(at("09:58", 30))
    assert [p["exit_plan"]["entry_ref"] for p in run.state["open"]] == [BASE + 115.1]
    assert run.state["closed"][0]["exit_reason"] == "stop" and run.state["closed"][0]["exit_ts"].endswith("09:56:59")
    assert run.a["gap"] is not None, "the other trade is still being checked until ticks return"
    broker.data["IDX"].append(candle("09:58", BASE + 112, BASE + 113, BASE + 104, BASE + 106))
    run.session.advance(at("10:00", 30))
    assert not run.state["open"] and run.state["closed"][1]["exit_ts"].endswith("09:58:59")


def test_restart_keeps_both():
    run, now = two()
    again = Run("mother", start="09:56", state=json.loads(json.dumps(run.state)), max_open=2)
    assert len(again.state["open"]) == 2 and {l["key"] for p in again.state["open"] for l in p["legs"]} <= set(again.keys)


def test_it_can_be_changed_on_a_running_test():
    run, now = ready(BULL)
    assert run.session.update_params({"max_open": 2}, at(now))["max_open"] == 2
    with pytest.raises(SpecError):
        run.session.update_params({"max_open": 0}, at(now))


def test_backtest_takes_the_second_lot_too():
    rows = BULL + NEXT + [(133, 137, 131, 135), (135, 136, 133, 134)]
    day = bt_day(rows, [])
    base = dict(capital=10_000_000, max_trades=10, daily_loss=10_000_000, loss_cap=0, max_spread_pct=50, target_r=20)
    one, note, _ = algo_backtest.mother_day(day, rules(**base), 0.0, None)
    both, _, _ = algo_backtest.mother_day(bt_day(rows, []), rules(**base, max_open=2), 0.0, None)
    assert len(one) == 1 and any("a position is open" in x for x in note["skipped"])
    assert len(both) == 2
    need = [t["entry"] * t["qty"] for t in both]
    less, note, _ = algo_backtest.mother_day(bt_day(rows, []), rules(**{**base, "capital": sum(need) - 10}, max_open=2), 0.0, None)
    assert len(less) == 1 and any("capital" in x for x in note["skipped"])

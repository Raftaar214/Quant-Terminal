"""The option alarm: Shubham's arithmetic, his two test days played through the real engine, the live reading with a
fake Upstox, the token store. Prices here are synthetic except the two test days, which come from NIFTY_GIFT_SYNTH.csv."""
from __future__ import annotations

import io
import json
import math
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from alarm_core import FIRST, LAST, Day, hhmm, pick_atm, time_value
from engine import Engine, ReplayClient
from store import Logs, NoLogs, Settings, protect, read_token_file, unprotect
from upstox_client import INDEX_KEY, IST, FeedError, TokenError, Upstox

SYNTH = Path(r"D:\NIFTY_3col_1min\NIFTY_GIFT_SYNTH.csv")


def at(day: str, minute: int, second: float = 2.5) -> datetime:
    y, m, d = map(int, day.split("-"))
    return datetime(y, m, d, minute // 60, minute % 60, tzinfo=IST) + timedelta(seconds=second)


# ------------------------------------------------------------------------------------------------ arithmetic
def test_atm_is_the_strike_where_call_and_put_are_closest_and_ties_take_the_lower_strike():
    assert pick_atm({100: 10, 150: 7, 200: 3}, {100: 2, 150: 6, 200: 12}) == (150, 7, 6)
    assert pick_atm({100: 5, 150: 4}, {100: 4, 150: 5}) == (100, 5, 4)
    assert pick_atm({100: 5}, {150: 5}) is None, "a strike needs both legs"


def test_time_value_is_twice_the_cheaper_leg():
    assert time_value(25700, 80, 50) == pytest.approx(100) == 2 * min(80, 50)
    assert time_value(25700, 40, 70) == pytest.approx(80)


def test_minutes_left_and_the_ratio_formula():
    d = Day()
    for m in range(555, 560):
        d.add(m, 25700, 50, 50)                      # morning value 100
    for m in range(560, 563):
        d.add(m, 25700, 60, 60)                      # time value 120
    assert Day.minutes_left(FIRST) == 368 and Day.minutes_left(LAST) == 31
    assert d.morning() == 100 and d.value_now(562) == 120
    assert d.ratio(562) == pytest.approx(1.2 * math.sqrt(373 / 368))
    assert d.ratio(561) is None, "no ratio before 09:22"


def test_value_now_counts_from_0920_and_needs_three_readings():
    d = Day()
    for m in range(555, 560):
        d.add(m, 25700, 50, 50)
    d.add(560, 25700, 10, 10)
    d.add(561, 25700, 10, 10)
    assert d.value_now(561) is None, "two readings from 09:20 are not enough (09:15-09:19 do not count)"
    d.add(562, 25700, 10, 10)
    assert d.value_now(562) == 20


def test_morning_value_needs_three_of_the_five_readings():
    d = Day()
    d.add(555, 25700, 50, 50)
    d.add(556, 25700, 40, 40)
    assert d.morning() is None
    d.add(559, 25700, 60, 60)
    assert d.morning() == 100


# ------------------------------------------------------------------------------------------------ Shubham's test days
def replay(day: str):
    clock = {"now": at(day, 555)}
    client = ReplayClient(str(SYNTH), day, lambda: clock["now"])
    engine = Engine(lambda: client, NoLogs(), mode="replay", pause=lambda s: None)
    for minute in range(556, 901):
        clock["now"] = at(day, minute)
        engine.step(clock["now"])
    return engine


@pytest.mark.skipif(not SYNTH.exists(), reason="NIFTY_GIFT_SYNTH.csv not on this PC")
def test_22_september_2026_alarm_at_1355_with_1_69():
    snap = replay("2026-09-22").snapshot()
    assert round(snap.morning, 1) == 95.0
    hit = snap.hit
    assert hhmm(hit.minute) == "13:55" and round(hit.ratio, 2) == 1.69 and round(hit.value_now, 1) == 80.8 and hit.left == 95
    assert round(snap.highest[1], 2) == 2.08
    assert snap.alarm_seq == 1 and snap.state == "done"


@pytest.mark.skipif(not SYNTH.exists(), reason="NIFTY_GIFT_SYNTH.csv not on this PC")
def test_1_december_2026_no_alarm_highest_1_09_at_1459():
    snap = replay("2026-12-01").snapshot()
    assert round(snap.morning, 1) == 154.3
    assert snap.hit is None and snap.alarm_seq == 0
    assert hhmm(snap.highest[0]) == "14:59" and round(snap.highest[1], 2) == 1.09


# ------------------------------------------------------------------------------------------------ live, with a fake Upstox
DAY = "2026-12-08"
STRIKES = [25600 + 50 * i for i in range(5)]
ATM = 25700


def tv_of(minute):
    """100 all morning and day; 30 from 13:00, so the ratio first passes 1.5 at 12:45 and falls back after 13:00."""
    return 30.0 if minute >= 780 else 100.0


class FakeUpstox:
    def __init__(self, clock, expiry=DAY, refuse=False):
        self.clock, self.expiry, self.refuse = clock, expiry, refuse
        self.live_calls, self.history_calls = [], 0

    def price(self, key, minute):
        if key == INDEX_KEY:
            return float(ATM)
        _, kind, strike, _ = key.split("|")
        strike, half = float(strike), tv_of(minute) / 2
        return max(0.05, half + 0.5 * (ATM - strike)) if kind == "CE" else max(0.05, half + 0.5 * (strike - ATM))

    def contracts(self):
        if self.refuse:
            raise TokenError("Upstox refused the token")
        return [dict(expiry=e, strike_price=s, instrument_type=k, instrument_key=f"F|{k}|{s}|{e}")
                for e in sorted({self.expiry, "2026-12-15"}) for s in STRIKES for k in ("CE", "PE")]

    def spot(self):
        return float(ATM)

    def minute_closes(self, keys, start):
        minute = start.hour * 60 + start.minute
        self.live_calls.append(minute)
        now = self.clock()
        if (now - start).total_seconds() < 60:
            return {}
        return {k: self.price(k, minute) for k in keys}

    def forming_prices(self, keys, start):
        minute = start.hour * 60 + start.minute
        if not 0 <= (self.clock() - start).total_seconds() < 60:
            return {}
        return {k: self.price(k, minute) for k in keys}

    def intraday(self, key):
        self.history_calls += 1
        now = self.clock()
        upto = now.hour * 60 + now.minute - 2          # history arrives a minute late
        return {m: (self.price(key, m),) * 3 for m in range(555, upto + 1)}


def run(engine, clock, minutes, second=2.5):
    for minute in minutes:
        for s in (second, second + 0.5):
            clock["now"] = at(DAY, minute, s)
            engine.step(clock["now"])


def test_reads_each_minute_live_from_0915_and_the_alarm_stays_on_after_the_ratio_falls(tmp_path):
    clock = {"now": at(DAY, 540)}
    fake = FakeUpstox(lambda: clock["now"])
    logs = Logs(tmp_path)
    engine = Engine(lambda: fake, logs, pause=lambda s: None)
    run(engine, clock, range(540, 556))
    assert engine.snapshot().state == "before_open"
    run(engine, clock, range(556, 901))
    snap = engine.snapshot()
    assert fake.history_calls == 0, "started before the open: every minute read live"
    assert hhmm(snap.hit.minute) == "12:45" and snap.hit.ratio >= 1.5
    assert snap.ratio < 1.5 and snap.hit is not None, "ratio fell back, alarm stays"
    assert snap.alarm_seq == 1 and snap.state == "done"
    rows = (tmp_path / "logs" / "alarm_log.csv").read_text().splitlines()
    assert rows[1].startswith(f"{DAY},live,{DAY},ALARM,12:45,1.50") and "DAY END" in rows[2]
    minutes = (tmp_path / "logs" / "minutes_20261208.csv").read_text().splitlines()
    assert len(minutes) == 1 + (900 - 555) and minutes[1].startswith("09:15,25700,50.00,50.00,100.00")


def test_at_1423_the_window_shows_the_1423_minute_live_and_the_1422_minute_final(tmp_path):
    clock = {"now": at(DAY, 540)}
    fake = FakeUpstox(lambda: clock["now"])
    engine = Engine(lambda: fake, Logs(tmp_path), pause=lambda s: None)
    run(engine, clock, range(540, 863))
    for sec in (3.0, 12.0, 30.0):
        clock["now"] = at(DAY, 863, sec)
        engine.step(clock["now"])
    snap = engine.snapshot()
    assert hhmm(snap.live_minute) == "14:23", "the minute now forming, read live"
    assert hhmm(snap.minute) == "14:22", "the last closed minute"
    assert snap.live_left == 67 and snap.live_strike == ATM and snap.live_ratio is not None
    assert snap.live_read == "14:23:30"


def test_the_alarm_waits_for_the_minute_to_close(tmp_path):
    clock = {"now": at(DAY, 540)}
    fake = FakeUpstox(lambda: clock["now"])
    engine = Engine(lambda: fake, Logs(tmp_path), pause=lambda s: None)
    run(engine, clock, range(540, 765))                  # up to 12:44 closed
    clock["now"] = at(DAY, 765, 30.0)                    # 12:45:30, 12:45 still forming
    engine.step(clock["now"])
    snap = engine.snapshot()
    assert hhmm(snap.live_minute) == "12:45" and snap.live_ratio >= 1.5
    assert snap.hit is None and snap.alarm_seq == 0, "no alarm on a minute that has not closed"
    run(engine, clock, [766])                            # 12:46:02.5: 12:45 closed
    snap = engine.snapshot()
    assert hhmm(snap.hit.minute) == "12:45" and snap.alarm_seq == 1


def test_a_live_reading_older_than_15_seconds_is_not_shown(tmp_path):
    clock = {"now": at(DAY, 540)}
    fake = FakeUpstox(lambda: clock["now"])
    engine = Engine(lambda: fake, Logs(tmp_path), pause=lambda s: None)
    run(engine, clock, range(540, 700))
    clock["now"] = at(DAY, 700, 10.0)
    engine.step(clock["now"])
    assert engine.snapshot().live_minute == 700
    fake.forming_prices = lambda keys, start: {}         # live prices stop coming
    clock["now"] = at(DAY, 701, 30.0)
    engine.step(clock["now"])
    assert engine.snapshot().live_minute is None


def test_forming_prices_reads_the_minute_now_forming():
    start = at(DAY, 863, 0)
    want = int(start.timestamp() * 1000)

    def opener(request, timeout):
        return Reply({"status": "success", "data": {
            "a": {"instrument_token": "NSE_FO|1", "live_ohlc": {"close": 10.5, "volume": 0, "ts": want}},
            "b": {"instrument_token": "NSE_FO|2", "live_ohlc": {"close": 9.0, "volume": 5, "ts": want - 60000}},
            "d": {"instrument_token": INDEX_KEY, "live_ohlc": {"close": 25700.0, "volume": 0, "ts": want}}}})

    got = Upstox("tok", opener).forming_prices(["NSE_FO|1", "NSE_FO|2", INDEX_KEY], start)
    assert got == {"NSE_FO|1": 10.5, INDEX_KEY: 25700.0}


def test_started_late_fills_the_morning_from_history(tmp_path):
    clock = {"now": at(DAY, 580)}
    fake = FakeUpstox(lambda: clock["now"])
    engine = Engine(lambda: fake, Logs(tmp_path), pause=lambda s: None)
    run(engine, clock, range(580, 640))
    snap = engine.snapshot()
    assert snap.morning == 100 and fake.history_calls > 0
    assert set(engine.data.readings) == set(range(555, 639)), "every minute up to the last one ended"


def test_restarted_after_the_alarm_shows_it_again_without_the_sound(tmp_path):
    clock = {"now": at(DAY, 540)}
    fake = FakeUpstox(lambda: clock["now"])
    run(Engine(lambda: fake, Logs(tmp_path), pause=lambda s: None), clock, range(540, 800))
    again = Engine(lambda: fake, Logs(tmp_path), pause=lambda s: None)
    run(again, clock, range(820, 830))
    snap = again.snapshot()
    assert hhmm(snap.hit.minute) == "12:45" and snap.alarm_seq == 0


def test_not_expiry_day_is_off_unless_test_mode(tmp_path):
    clock = {"now": at(DAY, 600)}
    fake = FakeUpstox(lambda: clock["now"], expiry="2026-12-15")
    engine = Engine(lambda: fake, Logs(tmp_path), pause=lambda s: None)
    engine.step(clock["now"])
    snap = engine.snapshot()
    assert snap.state == "not_expiry" and "Tue 15 Dec 2026" in snap.message
    engine.set_test_mode(True)
    run(engine, clock, range(600, 610))
    assert engine.snapshot().state == "running" and engine.snapshot().mode == "test"


def test_next_morning_the_alarm_is_off(tmp_path):
    clock = {"now": at(DAY, 540)}
    fake = FakeUpstox(lambda: clock["now"])
    engine = Engine(lambda: fake, Logs(tmp_path), pause=lambda s: None)
    run(engine, clock, range(540, 800))
    assert engine.snapshot().hit is not None
    clock["now"] = at("2026-12-09", 540)
    engine.step(clock["now"])
    snap = engine.snapshot()
    assert snap.hit is None and snap.state == "not_expiry"


def test_a_refused_token_is_shown_and_retried(tmp_path):
    clock = {"now": at(DAY, 600)}
    fake = FakeUpstox(lambda: clock["now"], refuse=True)
    engine = Engine(lambda: fake, Logs(tmp_path), pause=lambda s: None)
    engine.step(clock["now"])
    assert engine.snapshot().state == "token_refused"
    fake.refuse = False
    clock["now"] += timedelta(seconds=31)
    engine.step(clock["now"])
    assert engine.snapshot().state != "token_refused"


def test_no_token_saved():
    def factory():
        raise TokenError("No Upstox token saved")
    engine = Engine(factory, NoLogs())
    engine.step(at(DAY, 600))
    assert engine.snapshot().state == "no_token"


# ------------------------------------------------------------------------------------------------ Upstox client
class Reply:
    def __init__(self, body):
        self.body = json.dumps(body).encode()

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_minute_closes_keeps_only_the_wanted_minute_and_traded_legs():
    start = at(DAY, 600, 0)
    want = int(start.timestamp() * 1000)
    seen = []

    def opener(request, timeout):
        seen.append(request.full_url)
        return Reply({"status": "success", "data": {
            "a": {"instrument_token": "NSE_FO|1", "prev_ohlc": {"close": 10.5, "volume": 5, "ts": want}},
            "b": {"instrument_token": "NSE_FO|2", "prev_ohlc": {"close": 9.0, "volume": 5, "ts": want - 60000}},
            "c": {"instrument_token": "NSE_FO|3", "prev_ohlc": {"close": 8.0, "volume": 0, "ts": want}},
            "d": {"instrument_token": INDEX_KEY, "prev_ohlc": {"close": 25700.0, "volume": 0, "ts": want}}}})

    got = Upstox("tok", opener).minute_closes(["NSE_FO|1", "NSE_FO|2", "NSE_FO|3", INDEX_KEY], start)
    assert got == {"NSE_FO|1": 10.5, INDEX_KEY: 25700.0}
    assert "instrument_key=NSE_FO%7C1,NSE_FO%7C2,NSE_FO%7C3,NSE_INDEX%7CNifty%2050&interval=I1" in seen[0]


def test_a_refused_token_raises_token_error():
    def opener(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 401, "no", {}, io.BytesIO(b""))
    with pytest.raises(TokenError):
        Upstox("tok", opener).contracts()
    with pytest.raises(TokenError):
        Upstox("  ")


def test_requests_name_the_program_because_upstox_blocks_the_python_default():
    seen = []

    def opener(request, timeout):
        seen.append(request.get_header("User-agent"))
        return Reply({"status": "success", "data": {"x": {"last_price": 25700.0}}})
    assert Upstox("tok", opener).spot() == 25700.0
    assert seen[0] and "Python" not in seen[0]


def test_a_firewall_block_is_not_reported_as_a_bad_token():
    def opener(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 403, "no", {}, io.BytesIO(b'{"title":"Error 1010","type":"https://developers.cloudflare.com/x"}'))
    with pytest.raises(FeedError, match="firewall"):
        Upstox("tok", opener).spot()


def test_intraday_candles_by_minute():
    def opener(request, timeout):
        return Reply({"status": "success", "data": {"candles": [["2026-12-08T09:16:00+05:30", 1, 12, 9, 11, 100, 0],
                                                                ["2026-12-08T09:15:00+05:30", 1, 10, 8, 9, 100, 0]]}})
    assert Upstox("tok", opener).intraday("NSE_FO|1") == {556: (12.0, 9.0, 11.0), 555: (10.0, 8.0, 9.0)}


def test_feed_error_on_failure_status():
    def opener(request, timeout):
        return Reply({"status": "error", "errors": [{"message": "too many requests"}]})
    with pytest.raises(FeedError, match="too many requests"):
        Upstox("tok", opener).spot()


# ------------------------------------------------------------------------------------------------ token store
def test_token_is_encrypted_on_disk_and_read_back(tmp_path):
    s = Settings(tmp_path)
    s.save_token("  secret-token-123 ")
    assert "secret-token-123" not in (tmp_path / "settings.json").read_text()
    assert s.token() == "secret-token-123" and unprotect(protect("x")) == "x"


def test_token_file_plain_or_json_wins_over_the_saved_token(tmp_path):
    s = Settings(tmp_path)
    s.save_token("saved")
    f = tmp_path / "tok.txt"
    f.write_text("from-file\n")
    s.save_token_file(str(f))
    assert s.token() == "from-file"
    f.write_text(json.dumps({"access_token": "json-token"}))
    assert s.token() == "json-token" and read_token_file(tmp_path / "missing.txt") == ""


def test_upstox_token_txt_next_to_the_program_is_used_when_nothing_else_is_saved(tmp_path):
    s = Settings(tmp_path)
    assert s.token() == "" and "upstox_token.txt" in s.describe()
    (tmp_path / "upstox_token.txt").write_text("folder-token\n")
    assert s.token() == "folder-token" and s.describe() == "Token read from upstox_token.txt"
    s.save_token("pasted")
    assert s.token() == "pasted", "a token saved with the button wins"


def test_the_python_backup_copy_finds_the_token_in_the_folder_above(tmp_path):
    (tmp_path / "upstox_token.txt").write_text("above")
    sub = tmp_path / "backup_run_with_python"
    sub.mkdir()
    assert Settings(sub).token() == "above"


def test_alarm_sound_keeps_beeping_until_stopped(monkeypatch):
    """The beeps never stop on their own (no 60 second limit); only Stop sound ends them."""
    import threading
    import time as real_time
    import option_alarm

    clock = [1000.0]
    monkeypatch.setattr(real_time, "time", lambda: clock[0])
    stop = threading.Event()
    beeps = []

    def beep(freq, ms):
        beeps.append(freq)
        clock[0] += 600            # ten minutes pass with every beep
        if len(beeps) >= 40:       # 400 minutes later the user presses Stop sound
            stop.set()

    stop_wait = stop.wait
    monkeypatch.setattr(stop, "wait", lambda t=None: stop_wait(0))
    option_alarm.Sound._play(stop, beep=beep)
    assert len(beeps) >= 40
    assert stop.is_set()


# ------------------------------------------------------------------------------------------------ how a ratio is written
def test_a_ratio_under_1_5_is_never_written_as_1_50():
    from alarm_core import ratio_text
    assert ratio_text(1.4951) == "1.49" and ratio_text(1.49999) == "1.49" and ratio_text(1.4949) == "1.49"
    assert ratio_text(1.5) == "1.50" and ratio_text(1.5001) == "1.50"
    assert ratio_text(1.685) == "1.69" and ratio_text(2.08) == "2.08" and ratio_text(0.989) == "0.99"


def test_the_minute_log_never_writes_a_ratio_under_1_5_as_1_500():
    from alarm_core import ratio_text
    assert ratio_text(1.49961, 3) == "1.499" and ratio_text(1.5, 3) == "1.500" and ratio_text(0.9921, 3) == "0.992"


def test_test_mode_hit_rings_the_sound_like_a_real_alarm():
    from option_alarm import rings_now
    from engine import Snapshot
    assert rings_now(Snapshot(mode="test", alarm_seq=1), seen=0)
    assert rings_now(Snapshot(mode="live", alarm_seq=1), seen=0)
    assert not rings_now(Snapshot(mode="test", alarm_seq=1), seen=1)   # already rang for this hit


def test_test_sound_button_beeps_a_few_seconds_then_stops_by_itself():
    import time as real_time
    from option_alarm import Sound
    beeps = []
    sound = Sound(beep=lambda freq, ms: (beeps.append(freq), real_time.sleep(0.01)))
    sound.test(seconds=0.3)
    assert sound.playing()
    real_time.sleep(0.8)
    assert not sound.playing() and beeps


def test_test_sound_never_cuts_short_a_real_alarm():
    import time as real_time
    from option_alarm import Sound
    sound = Sound(beep=lambda freq, ms: real_time.sleep(0.01))
    sound.start()                      # a real 1.5 alarm is beeping
    sound.test(seconds=0.2)
    real_time.sleep(0.5)
    assert sound.playing()             # still beeping until STOP SOUND
    sound.stop_now()

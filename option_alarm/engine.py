"""The alarm engine. step(now) is called about twice a second; it never sleeps, so tests drive it with any clock.

Every 3 seconds it also reads the minute now forming, so 14:23 is shown live during 14:23. The alarm itself only
uses closed minutes: each minute, about 2 seconds after it ends, it reads that minute's closing prices of the NIFTY weekly calls and puts
near the money (one Upstox request), picks the at-the-money strike as the NIFTY_GIFT_SYNTH file does and works out the
ratio. Minutes it missed (started late, internet gap) are filled from Upstox's one-minute history.
"""
from __future__ import annotations

import csv
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional, Set

from alarm_core import FIRST, LAST, LIMIT, MORNING, OPEN, Day, Hit, hhmm, pick_atm
from upstox_client import INDEX_KEY, IST, FeedError, TokenError

GRACE_SEC = 2.0          # read a minute this long after it ends
LIVE_TRY_SEC = 25.0      # after this, a minute not read live is left to the history fill
WIDTH = 400.0            # live: strikes within this many points of NIFTY
RETRY_SEC = 30.0
FILL_EVERY_SEC = 45.0
FORMING_EVERY_SEC = 3.0  # how often the minute now forming is read
FORMING_STALE_SEC = 15.0 # a forming-minute reading older than this is not shown


@dataclass
class Snapshot:
    mode: str = "live"                    # live / test / replay
    day: str = ""
    expiry: str = ""
    state: str = "starting"               # starting, no_token, token_refused, error, not_expiry, before_open, morning, running, done
    message: str = "Starting..."
    minute: Optional[int] = None          # latest reading shown
    ratio: Optional[float] = None
    morning: Optional[float] = None
    morning_count: int = 0
    value_now: Optional[float] = None
    left: Optional[int] = None
    strike: Optional[float] = None
    ce: Optional[float] = None
    pe: Optional[float] = None
    highest: Optional[tuple] = None
    hit: Optional[Hit] = None
    alarm_seq: int = 0                    # goes up by one when a sound should play
    updated: str = ""
    problem: str = ""
    # the minute now forming (14:23 at 14:23:30): shown live, updated every few seconds; the alarm waits for it to close
    live_minute: Optional[int] = None
    live_ratio: Optional[float] = None
    live_value_now: Optional[float] = None
    live_left: Optional[int] = None
    live_strike: Optional[float] = None
    live_ce: Optional[float] = None
    live_pe: Optional[float] = None
    live_read: str = ""


class Engine:
    def __init__(self, client_factory: Callable, logs, test_mode: bool = False, mode: str = "live",
                 pause: Callable[[float], None] = time.sleep):
        self.client_factory = client_factory
        self.logs = logs
        self.test_mode = test_mode
        self.mode = mode
        self.pause = pause
        self.lock = threading.Lock()
        self.snap = Snapshot(mode=self._mode_name())
        self._day_date: Optional[date] = None
        self._reset_day()

    # ------------------------------------------------------------------------------------------ public
    def snapshot(self) -> Snapshot:
        with self.lock:
            return Snapshot(**vars(self.snap))

    def set_test_mode(self, on: bool) -> None:
        with self.lock:
            self.test_mode = on
            self._day_date = None          # set up the day again

    def reconnect(self) -> None:
        with self.lock:
            self.client = None
            self.next_try = None

    def step(self, now: datetime) -> None:
        with self.lock:
            try:
                self._step(now)
            except TokenError as exc:
                self.client = None
                self.next_try = now + timedelta(seconds=RETRY_SEC)
                self._set("token_refused", f"{exc}. Click 'Token' to save a new one.", problem=str(exc))
            except FeedError as exc:
                self.next_try = now + timedelta(seconds=10)
                self.snap.problem = f"{now.strftime('%H:%M:%S')} {exc}. Trying again."

    # ------------------------------------------------------------------------------------------ the day
    def _mode_name(self) -> str:
        return self.mode if self.mode == "replay" else ("test" if self.test_mode else "live")

    def _reset_day(self) -> None:
        self.data = Day()
        self.client = None
        self.ready = False
        self.active = False
        self.expiry = ""
        self.strikes: Dict[float, Dict[str, str]] = {}
        self.spot: Optional[float] = None
        self.hit: Optional[Hit] = None
        self.sound_done = False
        self.next_try: Optional[datetime] = None
        self.next_fill: Optional[datetime] = None
        self.next_live: Optional[datetime] = None
        self.next_forming: Optional[datetime] = None
        self.forming = None                               # (minute, strike, ce, pe, read at)
        self.newest: Optional[int] = None                 # newest closed minute and when it was read
        self.newest_read = ""
        self.gave_up: Set[int] = set()
        self.end_written = False

    def _set(self, state: str, message: str, problem: str = "") -> None:
        self.snap.state, self.snap.message = state, message
        if problem:
            self.snap.problem = problem

    def _step(self, now: datetime) -> None:
        if self._day_date != now.date():
            self._day_date = now.date()
            self._reset_day()
            seq = self.snap.alarm_seq
            self.snap = Snapshot(mode=self._mode_name(), day=now.date().isoformat(), alarm_seq=seq)
        if self.next_try and now < self.next_try:
            return
        if self.client is None:
            try:
                self.client = self.client_factory()
            except TokenError as exc:
                self.next_try = now + timedelta(seconds=5)
                self._set("no_token", f"{exc}. Click 'Token' to add it.")
                return
        if not self.ready:
            self._setup(now)
            if not self.ready:
                return
        if not self.active:
            return
        if self._collect(now):
            self._read_forming(now)
            self._publish(now)

    def _setup(self, now: datetime) -> None:
        today = now.date().isoformat()
        contracts = self.client.contracts()
        expiries = sorted({str(c.get("expiry"))[:10] for c in contracts if c.get("instrument_type") in ("CE", "PE")})
        later = [e for e in expiries if e >= today]
        if not later:
            raise FeedError("Upstox listed no NIFTY option expiry")
        self.expiry = later[0]
        self.strikes = {}
        for c in contracts:
            if str(c.get("expiry"))[:10] == self.expiry and c.get("instrument_type") in ("CE", "PE"):
                self.strikes.setdefault(float(c["strike_price"]), {})[c["instrument_type"]] = c["instrument_key"]
        self.strikes = {k: v for k, v in self.strikes.items() if "CE" in v and "PE" in v}
        self.snap.expiry = self.expiry
        self.snap.mode = self._mode_name()
        self.ready = True
        self.active = self.expiry == today or self.test_mode
        if not self.active:
            nice = datetime.strptime(self.expiry, "%Y-%m-%d").strftime("%a %d %b %Y")
            self._set("not_expiry", f"Not weekly expiry today. Next weekly expiry: {nice}. Alarm off.")
            return
        self.sound_done = self.logs.hit_logged(today, self._mode_name())
        self.end_written = self.logs.end_logged(today, self._mode_name())
        self._set("before_open", "Waiting for the 09:15 open.")

    # ------------------------------------------------------------------------------------------ prices
    def _finished(self, now: datetime) -> int:
        """The latest minute whose candle can be read now."""
        minute = now.hour * 60 + now.minute
        return minute - 1 if now.second + now.microsecond / 1e6 >= GRACE_SEC else minute - 2

    def _minute_start(self, now: datetime, minute: int) -> datetime:
        return datetime(now.year, now.month, now.day, minute // 60, minute % 60, tzinfo=IST)

    def _collect(self, now: datetime) -> bool:
        """Reads what is due. False before the open (nothing to show yet)."""
        finished = min(self._finished(now), LAST)
        if finished < OPEN:
            self._set("before_open", "Waiting for the 09:15 open.")
            return False
        need = [m for m in range(OPEN, finished + 1) if m not in self.data.readings and m not in self.gave_up]
        if not need:
            return True
        latest = self._finished(now)
        if need[-1] == latest:                                   # the minute that just ended: read it live
            age = (now - self._minute_start(now, latest + 1)).total_seconds()
            got = False
            if self.next_live is None or now >= self.next_live:
                got = self._read_live(now, latest)
                if not got:
                    self.next_live = now + timedelta(seconds=3)
            if got or age <= LIVE_TRY_SEC:
                need = need[:-1]                                 # read, or still worth reading live
        if need and (self.next_fill is None or now >= self.next_fill):
            self.next_fill = now + timedelta(seconds=FILL_EVERY_SEC)
            self._fill(now, need)
        return True

    def _keys_near(self, spot: float) -> List[str]:
        keys = [INDEX_KEY]
        for strike, legs in sorted(self.strikes.items()):
            if abs(strike - spot) <= WIDTH:
                keys += [legs["CE"], legs["PE"]]
        return keys

    def _read_live(self, now: datetime, minute: int) -> bool:
        if self.spot is None:
            self.spot = self.client.spot()
        closes = self.client.minute_closes(self._keys_near(self.spot), self._minute_start(now, minute))
        if INDEX_KEY in closes:
            self.spot = closes[INDEX_KEY]
        return self._add(minute, closes)

    def _add(self, minute: int, closes: Dict[str, float]) -> bool:
        ce = {s: closes[legs["CE"]] for s, legs in self.strikes.items() if legs["CE"] in closes}
        pe = {s: closes[legs["PE"]] for s, legs in self.strikes.items() if legs["PE"] in closes}
        atm = pick_atm(ce, pe)
        if atm is None:
            return False
        self.data.add(minute, *atm)
        return True

    def _read_forming(self, now: datetime) -> None:
        """The minute now forming, every few seconds, so 14:23 shows during 14:23. Only for showing: a failed read
        is skipped (the closed minutes carry on as before)."""
        minute = now.hour * 60 + now.minute
        if not OPEN <= minute <= LAST or not hasattr(self.client, "forming_prices"):
            return
        if self.next_forming is not None and now < self.next_forming:
            return
        self.next_forming = now + timedelta(seconds=FORMING_EVERY_SEC)
        if self.spot is None:
            self.spot = self.client.spot()
        try:
            prices = self.client.forming_prices(self._keys_near(self.spot), self._minute_start(now, minute))
        except FeedError:
            return
        if INDEX_KEY in prices:
            self.spot = prices[INDEX_KEY]
        ce = {s: prices[legs["CE"]] for s, legs in self.strikes.items() if legs["CE"] in prices}
        pe = {s: prices[legs["PE"]] for s, legs in self.strikes.items() if legs["PE"] in prices}
        atm = pick_atm(ce, pe)
        if atm is not None:
            self.forming = (minute, *atm, now)

    def _fill(self, now: datetime, minutes: List[int]) -> None:
        """Missed minutes from today's one-minute history: strikes from the day's NIFTY low - 150 to high + 250."""
        index = self.client.intraday(INDEX_KEY)
        if not index:
            return
        lo = min(v[1] for v in index.values()) - 150
        hi = max(v[0] for v in index.values()) + 250
        self.spot = index[max(index)][2]
        history: Dict[str, Dict[int, tuple]] = {}
        for strike, legs in sorted(self.strikes.items()):
            if lo <= strike <= hi:
                for kind in ("CE", "PE"):
                    history[legs[kind]] = self.client.intraday(legs[kind])
                    self.pause(0.05)
        latest = self._finished(now)
        for minute in minutes:
            closes = {key: rows[minute][2] for key, rows in history.items() if minute in rows}
            if not self._add(minute, closes) and minute < latest - 10:
                self.gave_up.add(minute)                       # no prices for this minute: Upstox has none

    # ------------------------------------------------------------------------------------------ results
    def _publish(self, now: datetime) -> None:
        d, s = self.data, self.snap
        today = now.date().isoformat()
        s.problem = ""
        s.morning, s.morning_count = d.morning(), d.morning_count()
        s.highest = d.highest()
        shown = [m for m in d.readings if FIRST <= m <= LAST and d.ratio(m) is not None]
        if d.readings:
            last = max(d.readings)
            r = d.readings[last]
            s.strike, s.ce, s.pe = r.strike, r.ce, r.pe
        if shown:
            m = max(shown)
            s.minute, s.ratio, s.value_now, s.left = m, d.ratio(m), d.value_now(m), d.minutes_left(m)
        if self.hit is None:
            hit = d.first_hit()
            if hit is not None:
                self.hit = hit
                s.hit = hit
                if not self.sound_done:
                    self.sound_done = True
                    s.alarm_seq += 1
                    self._safe(self.logs.write_hit, today, self._mode_name(), self.expiry, hit, s.morning)
        finished = self._finished(now)
        if finished >= LAST and (LAST in d.readings or finished >= LAST + 10):
            self._set("done", "Expiry day finished (14:59 was the last reading).")
            if not self.end_written:
                self.end_written = True
                self._safe(self.logs.write_end, today, self._mode_name(), self.expiry, d)
        elif s.morning is None:
            self._set("morning", f"Collecting the morning value ({s.morning_count} of 5 readings, 09:15-09:19).")
        elif finished < FIRST:
            self._set("morning", "Morning value ready. First ratio at 09:22 (shown about 09:23).")
        else:
            self._set("running", "Running. A new reading every minute.")
        self._publish_forming(now)
        if d.readings:
            newest = max(d.readings)
            if newest != self.newest:
                self.newest, self.newest_read = newest, now.strftime("%H:%M:%S")
            s.updated = f"{hhmm(newest)} candle, read at {self.newest_read}"
            self._safe(self.logs.write_minutes, today, self._mode_name(), d)

    def _publish_forming(self, now: datetime) -> None:
        s, f = self.snap, self.forming
        fresh = (f is not None and f[0] == now.hour * 60 + now.minute and f[0] not in self.data.readings
                 and (now - f[4]).total_seconds() <= FORMING_STALE_SEC)
        if not fresh:
            s.live_minute = s.live_ratio = s.live_value_now = s.live_left = None
            s.live_strike = s.live_ce = s.live_pe = None
            s.live_read = ""
            return
        minute, strike, ce, pe, read = f
        trial = Day()
        trial.readings = dict(self.data.readings)
        trial.add(minute, strike, ce, pe)
        s.live_minute, s.live_ratio = minute, trial.ratio(minute)
        s.live_value_now, s.live_left = trial.value_now(minute), trial.minutes_left(minute)
        s.live_strike, s.live_ce, s.live_pe = strike, ce, pe
        s.live_read = read.strftime("%H:%M:%S")

    def _safe(self, fn, *args) -> None:
        try:
            fn(*args)
        except OSError as exc:
            self.snap.problem = f"Could not write the log file ({type(exc).__name__}). Is it open in Excel?"


# ---------------------------------------------------------------------------------------------- replay
class ReplayClient:
    """Plays one day of a NIFTY_GIFT_SYNTH csv as if it were Upstox: each minute only that minute's ATM call and put."""

    def __init__(self, path: str, day: str, clock: Callable[[], datetime]):
        self.day, self.clock = day, clock
        self.rows: Dict[int, tuple] = {}
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                stamp = row.get("datetime", "")
                if not stamp.startswith(day):
                    continue
                try:
                    minute = int(stamp[11:13]) * 60 + int(stamp[14:16])
                    self.rows[minute] = (float(row["atm_strike"]), float(row["ce"]), float(row["pe"]))
                except (KeyError, ValueError):
                    continue
        if not self.rows:
            raise FeedError(f"No rows for {day} in that file")

    @staticmethod
    def _key(strike: float, kind: str) -> str:
        return f"REPLAY|{kind}|{strike:g}"

    def contracts(self) -> List[dict]:
        strikes = sorted({r[0] for r in self.rows.values()})
        return [dict(expiry=self.day, strike_price=s, instrument_type=k, instrument_key=self._key(s, k)) for s in strikes for k in ("CE", "PE")]

    def spot(self) -> float:
        return self.rows[min(self.rows)][0]

    def minute_closes(self, keys, minute_start: datetime) -> Dict[str, float]:
        minute = minute_start.hour * 60 + minute_start.minute
        if minute not in self.rows:
            return {}
        strike, ce, pe = self.rows[minute]
        return {self._key(strike, "CE"): ce, self._key(strike, "PE"): pe, INDEX_KEY: strike}

    def intraday(self, key: str) -> Dict[int, tuple]:
        now = self.clock()
        upto = now.hour * 60 + now.minute - 1
        if key == INDEX_KEY:
            return {m: (r[0], r[0], r[0]) for m, r in self.rows.items() if m <= upto}
        _, kind, strike = key.split("|")
        col = 1 if kind == "CE" else 2
        return {m: (r[col], r[col], r[col]) for m, r in self.rows.items() if m <= upto and f"{r[0]:g}" == strike}

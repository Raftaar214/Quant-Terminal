# NIFTY Option Alarm (for Rajeev's PC)

## Why
Shubham's rule for the GIFT and weekly synthetic strategy. On weekly expiry day the option time value should shrink
through the day. If it stays high or grows, the market is getting jumpy and no new tranche should be opened. The alarm
measures this as one number, every minute from 09:22 to 14:59.

## What the exe does
- On a **weekly expiry day** it opens a small window and keeps it on top of other windows. Every minute it shows the
  **alarm ratio** in large type, plus the morning value, value now, minutes left, ATM strike, call and put.
- The first time the ratio reaches **1.5**:
  - it beeps nonstop until **STOP SOUND** is pressed (the button shows only while it beeps);
  - a red banner shows **OPTION ALARM. NO NEW ENTRIES TODAY** with the time and ratio of the first hit;
  - the banner stays until the end of the day, even if the ratio falls back. If the exe is restarted, the banner comes
    back without the sound;
  - the time and ratio are written to `logs\alarm_log.csv`.
- On other days it shows "Not weekly expiry today. Next weekly expiry: ...  Alarm off." The next morning everything is
  off again.
- It **only reads prices**. It never places, changes or cancels an order.

## How the numbers are made (Shubham's mail)
Every minute, the NIFTY weekly contract expiring today is used:

| Step | Rule |
|---|---|
| ATM strike | the strike where call and put prices are closest, both traded that minute (same rule as the NIFTY_GIFT_SYNTH file) |
| Time value | call + put - abs(synthetic - strike) = 2 x the cheaper leg |
| Morning value | median of the time values 09:15 to 09:19 (at least 3 readings) |
| Value now | median of the last five time values, counted from 09:20 (at least 3 readings) |
| Minutes left | 15:30 minus now (368 at 09:22, 31 at 14:59) |
| Ratio | value now / morning value x square root of (373 / minutes left) |

**Where the prices come from:** Upstox, read only.
- **Live:** about 2 seconds after each minute ends, one request gets that minute's closing price for the calls and puts
  within 400 points of NIFTY. These are exactly the 1-minute candle closes the daily NIFTY_GIFT_SYNTH file is made
  from (checked on 6 live readings on 4 Dec).
- **Started late or lost internet:** the missing minutes are filled from Upstox's 1-minute history, using strikes from
  the day's low - 150 to high + 250, the same range as the daily file.
- **The minute now forming, live:** every 3 seconds the window also reads the minute that is still forming, so at 14:23
  it shows "alarm ratio at 14:23 LIVE, updating" (the same rule, with the 14:23 prices so far). The line under it also
  shows the last closed minute (for example "14:22 closed 1.12").
- **The alarm uses closed minutes only**, as in Shubham's rule and his two test days: the 14:23 minute is final about
  2 seconds after it ends (14:24:02), and only then can it set off the alarm. A jump inside a minute that falls back
  before the minute closes does not set it off.
- **Checked live on 4 Dec 2026** (exe run from a copy of `for_rajeev`): the live minute showed during that minute
  (14:30 at 14:30:20, 14:31 at 14:31:04), and the closed minutes 14:24 to 14:31 were exactly Upstox's 1-minute candle
  closes.

**Checked against Shubham's two days** (automatic tests, through the same engine the exe uses):
- **22 Sep 2026:** morning value 95.0, first hit 13:55 with ratio 1.69 (value now 80.8, minutes left 95), highest 2.08.
- **1 Dec 2026:** morning value 154.3, no alarm, highest 1.09 at 14:59.

## The Upstox token
**Normal way:** `upstox_token.txt` sits next to the exe, and the exe reads it with no clicking.
`for_rajeev\upstox_token.txt` holds Quant Terminal's Upstox token: read-only market data (Upstox "extended" token),
valid until **13 May 2027**. It is git-ignored. Keep the folder inside the office.

Other ways, through the **Token** button (these win over the file once saved):
1. **Paste the token.** It is saved encrypted for that Windows user on that PC (Windows DPAPI). It is never put
   inside the exe.
   - The best choice is an **Upstox Analytics token**: read-only market data, lasts about a year, cannot trade.
   - A normal daily login token also works, but it has to be pasted again every morning.
2. **Read the token from a file.** Use this when other code writes a fresh token every morning. The file can hold
   the token as plain text, or JSON with an `access_token` field. The exe reads the file again whenever Upstox refuses
   the old token, so a file updated before 09:15 needs nothing from Rajeev.

**Check** tests the token at once and shows the NIFTY price if it works.

## Files
| File | What |
|---|---|
| `for_rajeev\` | **the folder to copy to Rajeev's PC**: OptionAlarm.exe, upstox_token.txt, READ ME - Rajeev.txt, REQUIREMENTS.txt, backup_run_with_python\ |
| `for_rajeev\backup_run_with_python\` | the same program as Python files plus `run_alarm.bat`, only for when the exe is blocked (needs Python 3.10+, no pip packages) |
| `dist\OptionAlarm.exe` | the program as built (one file, no Python needed) |
| `logs\alarm_log.csv` | made next to the exe: one ALARM line at the first hit, one DAY END line per expiry day |
| `logs\minutes_YYYYMMDD.csv` | made next to the exe: every minute's strike, call, put, time value, value now and ratio |
| `settings.json` | made next to the exe: the saved (encrypted) token or the token file path |
| `replay_test_days.csv` | 22 Sep and 1 Dec 2026 from NIFTY_GIFT_SYNTH.csv, built into the exe for the replay |
| `alarm_core.py`, `engine.py`, `upstox_client.py`, `store.py`, `option_alarm.py` | the source |
| `tests\test_alarm.py` | 29 tests: `python -m pytest tests` |
| `build_exe.py` | rebuilds the exe: `python build_exe.py`, then copy `dist\OptionAlarm.exe` and the .py files into `for_rajeev\` |

If the exe's folder cannot be written to (for example Program Files), these files go to `%LOCALAPPDATA%\OptionAlarm`.

## Buttons
- **Token**: save or check the token.
- **Window size**: drag any edge or corner. The text grows or shrinks to fit (a small window hides the detail rows and keeps the ratio and banner big), and the next start opens at the same size and place.
- **Test sound**: plays the alarm beeps for 3 seconds, so you can check the PC's sound is on. It does nothing while
  a real alarm is beeping.
- **Replay a day**: plays 22 Sep or 1 Dec 2026, or any day from a NIFTY_GIFT_SYNTH csv, fast, with the real alarm
  and sound. Good for showing Rajeev what happens. **Back to live** returns. A real alarm always takes over a replay.
- **Test mode** (shown on days that are not expiry): runs with the next weekly contract to prove prices arrive on
  that PC. Its numbers are not meaningful because the day is not expiry, so its banner says TEST MODE, but at 1.5
  it still beeps until **STOP SOUND**, so the sound can be checked too.
- **On top**: keeps the window above other windows.
- **Logs folder**: opens the logs.

Command line: `OptionAlarm.exe --test`, `OptionAlarm.exe --replay builtin --date 2026-09-22 --speed 30`.

## What Rahul does
1. Copy the whole `for_rajeev` folder to Rajeev's PC, for example as `D:\OptionAlarm\`.
2. Start `OptionAlarm.exe`.
   - Windows may say "Windows protected your PC" because the exe is not signed. Click **More info, Run anyway**
     once.
   - If antivirus blocks it, allow it. If it cannot be allowed, use `backup_run_with_python\run_alarm.bat` (see
     REQUIREMENTS.txt).
3. Check that the message says "Not weekly expiry today. Next weekly expiry: Tue 08 Dec 2026". Click **Token**, then
   **Check**: it must show "Token works. NIFTY ..." (the window itself shows nothing about the token).
4. Tick **Test mode**. Within a minute it fills the day from history and shows numbers, which proves the token and
   internet work on that PC. Then untick it.
5. Click **Replay a day**, use 2026-09-22 and press Play. At 13:55 the red banner and the beeps must come, and the beeps go on until **STOP SOUND**. Make sure
   the PC's sound is on.
6. Reply to Shubham and give Rajeev his three steps (below).
7. **Tuesday 8 Dec:** Rajeev starts the exe before 09:15 and leaves it open all day. A start after 09:15 still works,
   because missed minutes are filled from history.

## What Rajeev does when the alarm hits
1. Open no new tranche for the rest of that day, buy or sell.
2. Do not close anything because of the alarm. Open tranches square up by the normal rule. Whatever is still open
   at 14:59 is closed as on any expiry day.
3. Next morning the alarm is off and trading is normal in the new weekly contract.

## Limits
- **Clock:** the PC's clock must be right. Windows sets it automatically; if it is more than a minute out, readings
  will not arrive.
- **No internet:** the window shows the problem in red and keeps trying. Missed minutes are filled when the internet
  is back.
- **Last week of the month and budget week:** the exe runs anyway. The strategy does not trade in those weeks, so
  the alarm can simply be ignored.

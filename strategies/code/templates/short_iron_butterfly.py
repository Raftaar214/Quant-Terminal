"""Short Iron Butterfly for the Quant Terminal code runner.

Buys the ATM - width put, sells the ATM put and call, and buys the ATM + width call.
Optional parameters: width, entry_dte, entry_time, exit_time, lots, strike_step,
target_pct and sl_pct. Set target_pct or sl_pct to 0 to turn it off.
"""
import math
import sys
from datetime import date

settings = {"width": "200", "entry_dte": "6", "entry_time": "09:20", "exit_time": "15:20", "lots": "1", "strike_step": "50", "target_pct": "0", "sl_pct": "0"}
today = expiry = entered = None
legs = []
credit = 0.0


def send(text):
    print(text, flush=True)


def price(kind, strike):
    send(f"QUOTE {strike} {kind}")
    return float(sys.stdin.readline().split()[1])


def minute_before(hhmm):
    total = int(hhmm[:2]) * 60 + int(hhmm[3:]) - 1
    return f"{total // 60:02d}:{total % 60:02d}"


def open_position(spot):
    global legs, credit, entered
    step, width = int(settings["strike_step"]), int(settings["width"])
    atm = int(math.floor(spot / step + 0.5)) * step
    plan = [("BUY", "PE", atm - width), ("SELL", "PE", atm), ("SELL", "CE", atm), ("BUY", "CE", atm + width)]
    prices = [price(kind, strike) for _, kind, strike in plan]
    if any(math.isnan(value) for value in prices):
        return
    for (action, kind, strike) in plan:
        send(f"{action} {kind} {strike} {settings['lots']}")
    send("ENTER")
    sys.stdin.readline()
    legs = [(action, kind, strike, value) for (action, kind, strike), value in zip(plan, prices)]
    credit = sum(value if action == "SELL" else -value for action, _, _, value in legs)
    entered = expiry


def should_exit(time):
    if today == expiry and time >= minute_before(settings["exit_time"]):
        return True
    target, stop = float(settings["target_pct"]), float(settings["sl_pct"])
    if credit <= 0 or not (target or stop):
        return False
    profit = 0.0
    for action, kind, strike, entry in legs:
        now = price(kind, strike)
        if math.isnan(now):
            return False
        profit += (entry - now) if action == "SELL" else (now - entry)
    return (target > 0 and profit >= target * credit) or (stop > 0 and profit <= -stop * credit)


for line in sys.stdin:
    parts = line.split()
    if not parts:
        continue
    if parts[0] == "PARAM":
        settings[parts[1]] = parts[2]
    elif parts[0] == "DAY":
        today, expiry = parts[1], parts[3]
    elif parts[0] == "BAR":
        time, spot = parts[1], float(parts[2])
        if legs:
            if should_exit(time):
                send("EXIT")
                legs = []
        elif entered != expiry and time >= settings["entry_time"] and not math.isnan(spot):
            days_left = (date.fromisoformat(expiry) - date.fromisoformat(today)).days
            if days_left <= int(settings["entry_dte"]) and not (today == expiry and time >= minute_before(settings["exit_time"])):
                open_position(spot)
        send("NEXT")
    elif parts[0] == "STOP":
        break

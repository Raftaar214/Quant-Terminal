"""Sell a 20 delta strangle at the entry time and close it at the exit time."""
import sys

params = {"entry": "09:30", "exit": "15:00", "delta": "20", "lots": "1"}


def send(text):
    print(text, flush=True)


def ask(text):
    send(text)
    return sys.stdin.readline().split()


for line in sys.stdin:
    parts = line.split()
    if not parts:
        continue
    if parts[0] == "PARAM":
        params[parts[1]] = parts[2]
    elif parts[0] == "BAR":
        time = parts[1]
        if time == params["entry"]:
            call = ask(f"STRIKE delta {params['delta']} CE")[1]
            put = ask(f"STRIKE delta {params['delta']} PE")[1]
            if call != "-1" and put != "-1":
                send(f"SELL CE {call} {params['lots']}")
                send(f"SELL PE {put} {params['lots']}")
                ask("ENTER 2.0")
        if time == params["exit"]:
            send("EXIT")
        send("NEXT")
    elif parts[0] == "STOP":
        break

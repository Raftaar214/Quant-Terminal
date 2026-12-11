"""Where the alarm keeps its settings and logs, and the token (encrypted with Windows DPAPI for this Windows user only)."""
from __future__ import annotations

import base64
import csv
import ctypes
import ctypes.wintypes as wt
import json
import os
import sys
from pathlib import Path
from typing import Optional

from alarm_core import Day, Hit, hhmm, ratio_text


# ------------------------------------------------------------------------------------------------ folder
def home() -> Path:
    """Next to the exe (or this script). If that folder cannot be written, %LOCALAPPDATA%\\OptionAlarm."""
    base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
    try:
        probe = base / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return base
    except OSError:
        other = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "OptionAlarm"
        other.mkdir(parents=True, exist_ok=True)
        return other


# ------------------------------------------------------------------------------------------------ DPAPI
class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _call(fn, data: bytes) -> bytes:
    src = _Blob(len(data), ctypes.cast(ctypes.create_string_buffer(data, len(data)), ctypes.POINTER(ctypes.c_char)))
    out = _Blob()
    if not fn(ctypes.byref(src), None, None, None, None, 0x01, ctypes.byref(out)):   # CRYPTPROTECT_UI_FORBIDDEN
        raise OSError("Windows could not protect or read the saved token")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def protect(text: str) -> str:
    return base64.b64encode(_call(ctypes.windll.crypt32.CryptProtectData, text.encode("utf-8"))).decode("ascii")


def unprotect(blob: str) -> str:
    return _call(ctypes.windll.crypt32.CryptUnprotectData, base64.b64decode(blob)).decode("utf-8")


# ------------------------------------------------------------------------------------------------ settings
TOKEN_FILE = "upstox_token.txt"


class Settings:
    """Where the token comes from, first match wins:
      1. a choice saved with the 'Token' button (settings.json: a token file path, or a pasted token kept
         encrypted with DPAPI);
      2. upstox_token.txt in the program's folder (or the folder above it, for the Python backup copy)."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.path = folder / "settings.json"

    def default_file(self) -> Path:
        for place in (self.folder, self.folder.parent):
            if (place / TOKEN_FILE).exists():
                return place / TOKEN_FILE
        return self.folder / TOKEN_FILE

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_token(self, token: str) -> None:
        data = self.load()
        data["token"] = protect(token.strip())
        data["token_file"] = ""
        self.path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def save_value(self, key: str, value) -> None:
        data = self.load()
        data[key] = value
        self.path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def save_token_file(self, path: str) -> None:
        data = self.load()
        data["token_file"] = path.strip()
        self.path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def describe(self) -> str:
        data = self.load()
        if data.get("token_file"):
            return f"Token read from file: {data['token_file']}"
        if data.get("token"):
            return "Token saved on this PC"
        if read_token_file(self.default_file()):
            return f"Token read from {TOKEN_FILE}"
        return f"No token yet (put it in {TOKEN_FILE} next to the program)"

    def token(self) -> str:
        data = self.load()
        if data.get("token_file"):
            return read_token_file(Path(data["token_file"]))
        if data.get("token"):
            try:
                return unprotect(data["token"])
            except (OSError, ValueError):
                return ""
        return read_token_file(self.default_file())


def read_token_file(path: Path) -> str:
    """A file with the token as plain text, or JSON with an access_token field."""
    try:
        text = path.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return ""
    if text.startswith("{"):
        try:
            data = json.loads(text)
            return str(data.get("access_token") or data.get("token") or "").strip()
        except ValueError:
            return ""
    return text.splitlines()[0].strip() if text else ""


# ------------------------------------------------------------------------------------------------ logs
class Logs:
    """logs/alarm_log.csv (one line when the alarm first hits, one line at the end of the day) and
    logs/minutes_YYYYMMDD.csv (every minute's strike, call, put, time value and ratio)."""

    HEAD = ["date", "mode", "expiry", "event", "time", "ratio", "value_now", "minutes_left", "morning_value", "highest_ratio", "highest_time"]

    def __init__(self, folder: Path):
        self.folder = folder / "logs"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.log = self.folder / "alarm_log.csv"

    def _append(self, row: dict) -> None:
        new = not self.log.exists()
        with self.log.open("a", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=self.HEAD)
            if new:
                writer.writeheader()
            writer.writerow(row)

    def events(self, day: str, mode: str) -> list:
        if not self.log.exists():
            return []
        with self.log.open(newline="", encoding="utf-8") as fh:
            return [r for r in csv.DictReader(fh) if r.get("date") == day and r.get("mode") == mode]

    def hit_logged(self, day: str, mode: str) -> bool:
        return any(r["event"] == "ALARM" for r in self.events(day, mode))

    def end_logged(self, day: str, mode: str) -> bool:
        return any(r["event"] == "DAY END" for r in self.events(day, mode))

    def write_hit(self, day: str, mode: str, expiry: str, hit: Hit, morning: float) -> None:
        self._append(dict(date=day, mode=mode, expiry=expiry, event="ALARM", time=hhmm(hit.minute), ratio=ratio_text(hit.ratio),
                          value_now=f"{hit.value_now:.1f}", minutes_left=hit.left, morning_value=f"{morning:.1f}"))

    def write_end(self, day: str, mode: str, expiry: str, data: Day) -> None:
        hit, top, morning = data.first_hit(), data.highest(), data.morning()
        self._append(dict(date=day, mode=mode, expiry=expiry, event="DAY END",
                          time=hhmm(hit.minute) if hit else "no alarm", ratio=ratio_text(hit.ratio) if hit else "",
                          value_now=f"{hit.value_now:.1f}" if hit else "", minutes_left=hit.left if hit else "",
                          morning_value=f"{morning:.1f}" if morning is not None else "",
                          highest_ratio=ratio_text(top[1]) if top else "", highest_time=hhmm(top[0]) if top else ""))

    def write_minutes(self, day: str, mode: str, data: Day) -> None:
        name = f"minutes_{day.replace('-', '')}{'' if mode == 'live' else '_' + mode}.csv"
        tmp = self.folder / (name + ".tmp")
        with tmp.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["time", "atm_strike", "ce", "pe", "time_value", "value_now", "minutes_left", "ratio"])
            for minute in sorted(data.readings):
                r = data.readings[minute]
                now, ratio = data.value_now(minute), data.ratio(minute)
                writer.writerow([hhmm(minute), f"{r.strike:g}", f"{r.ce:.2f}", f"{r.pe:.2f}", f"{r.tv:.2f}",
                                 f"{now:.2f}" if now is not None and minute >= 560 else "", data.minutes_left(minute),
                                 ratio_text(ratio, 3) if ratio is not None else ""])
        os.replace(tmp, self.folder / name)


class NoLogs:
    """Replay writes nothing."""

    def hit_logged(self, *a) -> bool:
        return False

    def end_logged(self, *a) -> bool:
        return True

    def write_hit(self, *a) -> None:
        pass

    def write_end(self, *a) -> None:
        pass

    def write_minutes(self, *a) -> None:
        pass

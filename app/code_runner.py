"""Run strategies written in Python, C, C++ or Java.

The program talks to the app over standard input and output, one line at a time, and receives
each minute only after it has closed. See strategies/code/README.md for the commands.
"""
from __future__ import annotations

import hashlib
import queue
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np

from .config import runtime_dir, strategies_dir
from .deciders import Bar, Decider, DayInfo, Enter, ExitAll, LegOrder
from .strategy_spec import CodeSpec, StrikeRule

BAR_TIMEOUT_SECONDS = 10
BUILD_TIMEOUT_SECONDS = 120
MAX_SOURCE_BYTES = 2_000_000
LANGUAGES: Dict[str, dict] = {
    "python": {"label": "Python", "suffix": ".py", "compiler": None},
    "c": {"label": "C", "suffix": ".c", "compiler": "gcc"},
    "cpp": {"label": "C++", "suffix": ".cpp", "compiler": "g++"},
    "java": {"label": "Java", "suffix": ".java", "compiler": "javac"},
}
_SUFFIX = {v["suffix"]: k for k, v in LANGUAGES.items()}


class CodeError(ValueError):
    """The code could not be saved, built or run."""


def code_dir() -> Path:
    path = strategies_dir() / "code"
    path.mkdir(parents=True, exist_ok=True)
    return path


def language_of(name: str) -> str:
    suffix = Path(name).suffix.lower()
    if suffix not in _SUFFIX:
        raise CodeError("Use a .py, .c, .cpp or .java file")
    return _SUFFIX[suffix]


def languages() -> List[dict]:
    out = []
    for key, item in LANGUAGES.items():
        tools = [item["compiler"]] + (["java"] if key == "java" else []) if item["compiler"] else []
        missing = [t for t in tools if shutil.which(t) is None]
        out.append({"id": key, "label": item["label"], "suffix": item["suffix"], "ready": not missing, "missing": missing})
    return out


def template(language: str) -> str:
    if language not in LANGUAGES:
        raise CodeError("Unknown language")
    return (code_dir() / "templates" / f"template{LANGUAGES[language]['suffix']}").read_text(encoding="utf-8")


def list_code() -> List[dict]:
    return [{"file": p.name, "language": _SUFFIX[p.suffix.lower()]} for p in sorted(code_dir().iterdir()) if p.is_file() and p.suffix.lower() in _SUFFIX]


def read_code(name: str) -> str:
    return _path(name).read_text(encoding="utf-8")


def _path(name: str) -> Path:
    if Path(name).name != name or name.startswith("."):
        raise CodeError("Invalid file name")
    language_of(name)
    path = code_dir() / name
    if not path.is_file():
        raise CodeError(f"Code file {name} was not found")
    return path


def save_code(name: str, source: str) -> str:
    clean = Path(str(name).strip()).name
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_\-]{0,60}\.(py|c|cpp|java)", clean):
        raise CodeError("File name may use letters, numbers, - and _ and must end in .py, .c, .cpp or .java")
    if not source.strip():
        raise CodeError("The code file is empty")
    if len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise CodeError("The code file is larger than 2 MB")
    (code_dir() / clean).write_text(source, encoding="utf-8", newline="\n")
    return clean


def delete_code(name: str) -> None:
    _path(name).unlink()


def _run_build(command: List[str], cwd: Path) -> None:
    try:
        done = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=BUILD_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        raise CodeError("Compiling took too long and was stopped") from None
    if done.returncode != 0:
        raise CodeError("Compile failed:\n" + (done.stderr or done.stdout)[-1500:])


def build(name: str) -> List[str]:
    """Compile if needed and return the command that starts the program."""
    path = _path(name)
    language = language_of(name)
    if language == "python":
        return [sys.executable, "-u", str(path)]
    item = LANGUAGES[language]
    if shutil.which(item["compiler"]) is None:
        raise CodeError(f"{item['label']} needs {item['compiler']}, which is not installed on this computer")
    digest = hashlib.sha1(path.read_bytes()).hexdigest()[:16]
    folder = runtime_dir() / "code_build" / f"{path.stem}_{digest}"
    folder.mkdir(parents=True, exist_ok=True)
    if language == "java":
        if shutil.which("java") is None:
            raise CodeError("Java needs java, which is not installed on this computer")
        match = re.search(r"public\s+(?:final\s+)?class\s+(\w+)", path.read_text(encoding="utf-8"))
        main = match.group(1) if match else path.stem
        target = folder / f"{main}.java"
        shutil.copyfile(path, target)
        if not (folder / f"{main}.class").exists():
            _run_build(["javac", target.name], folder)
        return ["java", "-cp", str(folder), main]
    binary = folder / ("strategy.exe" if sys.platform == "win32" else "strategy")
    if not binary.exists():
        _run_build([item["compiler"], "-O2", "-o", str(binary), str(path)] + (["-lm"] if language == "c" else []), folder)
    return [str(binary)]


class CodeDecider(Decider):
    def __init__(self, cfg: CodeSpec):
        self.cfg = cfg
        self.command = build(cfg.file)
        self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1, cwd=runtime_dir())
        self.lines: "queue.Queue[Optional[str]]" = queue.Queue()
        self.errors: List[str] = []
        threading.Thread(target=self._pump, args=(self.process.stdout, self.lines), daemon=True).start()
        self._error_reader = threading.Thread(target=self._drain, daemon=True)
        self._error_reader.start()
        self.next_id = 1
        for key, value in cfg.params:
            self._send(f"PARAM {key} {value}")
        self._send("READY")

    @staticmethod
    def _pump(stream, target) -> None:
        for line in stream:
            target.put(line.strip())
        target.put(None)

    def _drain(self) -> None:
        for line in self.process.stderr:
            self.errors = (self.errors + [line.rstrip()])[-12:]

    def _fail(self, message: str) -> None:
        try:
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        self._error_reader.join(timeout=1)
        detail = "\n".join(self.errors)
        self.close()
        if "usage:" in detail.lower():
            ready = " A ready version is saved as short_iron_butterfly.py." if "butterfly" in self.cfg.file.lower() and (code_dir() / "short_iron_butterfly.py").is_file() else ""
            raise CodeError(f"{self.cfg.file} is a standalone script that asks for command-line inputs, so it cannot run here. "
                            f"A code strategy must read each minute from Quant Terminal and reply with commands. Choose Load starter code to see the format.{ready}")
        raise CodeError(f"{self.cfg.file}: {message}" + (f"\n{detail}" if detail else ""))

    def _send(self, line: str) -> None:
        try:
            self.process.stdin.write(line + "\n")
            self.process.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            self._fail("the program stopped unexpectedly")

    def _read(self) -> str:
        try:
            line = self.lines.get(timeout=BAR_TIMEOUT_SECONDS)
        except queue.Empty:
            self._fail(f"no reply within {BAR_TIMEOUT_SECONDS} seconds. Each minute must end with NEXT")
        if line is None:
            self._fail("the program stopped unexpectedly")
        return line

    def start_day(self, info: DayInfo) -> None:
        self._send(f"DAY {info.day} {info.symbol} {info.expiry} {info.dte} {info.lot_size:g}")

    def end_day(self) -> None:
        self._send("ENDDAY")

    @staticmethod
    def _num(value: float) -> str:
        return f"{value:.4f}" if np.isfinite(value) else "NaN"

    def _strike_rule(self, parts: List[str], bar: Bar) -> str:
        kind = parts[-1].upper()
        if len(parts) != 4 or kind not in ("CE", "PE"):
            self._fail("STRIKE must look like: STRIKE delta 20 CE")
        names = {"delta": ("delta", "delta"), "premium": ("premium", "premium"), "atm": ("atm_offset", "n"), "points": ("atm_points", "points"), "straddle": ("pct_straddle", "pct")}
        if parts[1].lower() not in names:
            self._fail(f"unknown STRIKE rule {parts[1]}")
        rule, key = names[parts[1].lower()]
        try:
            value = float(parts[2])
        except ValueError:
            self._fail(f"STRIKE value {parts[2]} is not a number")
        strike = bar.select(kind, StrikeRule(rule, **{key: int(value) if key == "n" else value}, tolerance=None))
        return "STRIKE -1" if strike is None else f"STRIKE {strike:g}"

    def on_bar(self, bar: Bar) -> list:
        self._send(f"BAR {bar.time} {self._num(bar.spot)} {self._num(bar.forward)} {self._num(bar.atm)} {self._num(bar.straddle)} {self._num(bar.atm_iv)}")
        actions, legs = [], []
        while True:
            line = self._read()
            parts = line.split()
            if not parts:
                continue
            word = parts[0].upper()
            if word == "NEXT":
                if legs:
                    self._fail("legs were sent without ENTER before NEXT")
                return actions
            if word == "QUOTE" and len(parts) == 3:
                kind, strike = parts[2].upper(), float(parts[1])
                self._send(f"PRICE {self._num(bar.last(kind, strike))} {self._num(bar.high(kind, strike))} {self._num(bar.delta(kind, strike))}")
            elif word == "STRIKE":
                self._send(self._strike_rule(parts, bar))
            elif word in ("BUY", "SELL") and len(parts) == 4:
                kind = parts[1].upper()
                if kind not in ("CE", "PE"):
                    self._fail("legs must be CE or PE")
                try:
                    strike, lots = float(parts[2]), float(parts[3])
                except ValueError:
                    self._fail(f"bad leg: {line}")
                if lots <= 0:
                    self._fail("lots must be greater than 0")
                legs.append(LegOrder(word, kind, strike, lots))
            elif word == "ENTER":
                if not legs:
                    self._fail("ENTER needs at least one BUY or SELL line first")
                actions.append(Enter(legs, float(parts[1]) if len(parts) > 1 else None))
                legs = []
                self._send(f"ID {self.next_id}")
                self.next_id += 1
            elif word == "EXIT":
                actions.append(ExitAll(parts[1].lower() if len(parts) > 1 else "signal_exit"))
            else:
                self._fail(f"unknown command: {line[:80]}")

    def close(self) -> None:
        process = getattr(self, "process", None)
        if process is None:
            return
        try:
            if process.poll() is None:
                process.stdin.write("STOP\n")
                process.stdin.flush()
                process.wait(timeout=2)
        except (BrokenPipeError, OSError, ValueError, subprocess.TimeoutExpired):
            process.kill()
        try:
            process.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass


def check_code(name: str) -> dict:
    """Build the program and confirm it answers one sample minute."""
    from .strategy_spec import CodeSpec

    class Sample(Bar):
        time, minute, spot, spot_high, spot_low, forward, atm, step, straddle, atm_iv = "09:15", 555, 25000.0, 25000.0, 25000.0, 25000.0, 25000.0, 50.0, 200.0, 0.12

        def last(self, kind, strike):
            return 100.0

        def high(self, kind, strike):
            return 100.0

        def delta(self, kind, strike):
            return 0.5 if kind == "CE" else -0.5

        def select(self, kind, rule):
            return 25000.0

    decider = CodeDecider(CodeSpec(name))
    try:
        decider.start_day(DayInfo("2026-01-06", "NIFTY", "2026-01-06", 0, 65))
        decider.on_bar(Sample())
        decider.end_day()
    finally:
        decider.close()
    return {"ok": True, "message": f"{name} built and answered a test minute"}

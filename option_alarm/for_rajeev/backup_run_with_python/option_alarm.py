"""NIFTY Option Alarm - the window Rajeev keeps open on weekly expiry day.

  OptionAlarm.exe                       live (only does anything on weekly expiry day)
  OptionAlarm.exe --test                test mode: runs on any trading day with the next weekly contract
  OptionAlarm.exe --replay FILE|builtin --date 2026-09-22 [--speed 30]
                                        plays one day of a NIFTY_GIFT_SYNTH csv, 30 minutes a second

Reads market prices from Upstox only. Never places, changes or cancels an order.
"""
from __future__ import annotations

import argparse
import ctypes
import os
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import tkinter.font as tkfont

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from alarm_core import LIMIT, hhmm, ratio_text  # noqa: E402
from engine import Engine, ReplayClient, Snapshot  # noqa: E402
from store import Logs, NoLogs, Settings, home  # noqa: E402
from upstox_client import IST, FeedError, TokenError, Upstox  # noqa: E402

TITLE = "NIFTY Option Alarm"
ALARM_TEXT = "OPTION ALARM. NO NEW ENTRIES TODAY"
GREEN, AMBER, RED, BLUE, GREY = "#1b7f3b", "#c77700", "#c62828", "#1f5fa8", "#555555"
FONT_SIZES = {"big": 64, "head": 14, "body": 11, "bold": 11, "small": 9, "banner": 17, "badge": 10}
BOLD = ("big", "head", "bold", "banner", "badge")
MIN_SCALE = 0.2
SMALL_SCALE = 0.55


def rings_now(snap: Snapshot, seen: int) -> bool:
    """A new 1.5 hit the window has not rung for yet: beeps in live, replay and test mode alike."""
    return snap.alarm_seq > seen


def ist_now() -> datetime:
    return datetime.now(IST)


def bundled(name: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / name


class Worker(threading.Thread):
    """Calls engine.step about twice a second with a clock (the real one, or a replay clock)."""

    def __init__(self, engine: Engine, clock, every: float = 0.5):
        super().__init__(daemon=True)
        self.engine, self.clock, self.every = engine, clock, every
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            self.engine.step(self.clock())
            self.stop.wait(self.every)


class ReplayWorker(threading.Thread):
    def __init__(self, path: str, day: str, speed: float, on_ready, on_error):
        super().__init__(daemon=True)
        self.path, self.day, self.speed = path, day, speed
        self.on_ready, self.on_error = on_ready, on_error
        self.stop = threading.Event()
        self.engine = None

    def run(self):
        y, m, d = map(int, self.day.split("-"))
        clock = {"now": datetime(y, m, d, 9, 15, 2, tzinfo=IST)}
        try:
            client = ReplayClient(self.path, self.day, lambda: clock["now"])
        except (OSError, FeedError) as exc:
            self.on_error(str(exc))
            return
        self.engine = Engine(lambda: client, NoLogs(), mode="replay", pause=lambda s: None)
        self.on_ready(self.engine)
        for minute in range(556, 901):
            if self.stop.is_set():
                return
            clock["now"] = datetime(y, m, d, minute // 60, minute % 60, 2, 500000, tzinfo=IST)
            self.engine.step(clock["now"])
            self.stop.wait(1.0 / self.speed)


class Sound:
    def __init__(self, beep=None):
        self.stop = threading.Event()
        self.thread = None
        self.beep = beep

    def start(self):
        self.stop_now()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._play, args=(self.stop, self.beep), daemon=True)
        self.thread.start()

    def test(self, seconds: float = 3):
        """Test sound button: the alarm beeps for a few seconds, then stop. A real alarm already beeping is left alone."""
        if self.playing():
            return
        self.start()
        stop = self.stop
        timer = threading.Timer(seconds, stop.set)
        timer.daemon = True
        timer.start()

    @staticmethod
    def _play(stop, beep=None):
        """Two-tone beeps with no time limit: they go on until Stop sound (or the program is closed)."""
        try:
            import winsound
        except ImportError:
            winsound = None
        if beep is None:
            if winsound is None:
                return
            beep = winsound.Beep
        while not stop.is_set():
            try:
                beep(1500, 300)
                beep(1000, 300)
            except RuntimeError:                      # no beep device: use the Windows error sound instead
                if winsound is not None:
                    winsound.MessageBeep(winsound.MB_ICONHAND)
                stop.wait(0.6)
            stop.wait(0.15)

    def playing(self) -> bool:
        return self.thread is not None and self.thread.is_alive() and not self.stop.is_set()

    def stop_now(self):
        self.stop.set()


class App:
    def __init__(self, root: tk.Tk, args):
        self.root, self.args = root, args
        self.folder = home()
        self.settings = Settings(self.folder)
        self.logs = Logs(self.folder)
        self.sound = Sound()
        self.engine = Engine(self._client, self.logs, test_mode=args.test)
        self.worker = Worker(self.engine, ist_now)
        self.replay = None
        self.seen_seq = {"live": 0, "replay": 0}
        self._build()
        self.worker.start()
        if args.replay:
            path = str(bundled("replay_test_days.csv")) if args.replay == "builtin" else args.replay
            self.start_replay(path, args.date, args.speed)
        self._tick_job = self.root.after(300, self._tick)

    # ------------------------------------------------------------------------------------------ token
    def _client(self):
        return Upstox(self.settings.token())

    # ------------------------------------------------------------------------------------------ layout
    def _build(self):
        r = self.root
        r.title(TITLE)
        r.configure(bg="white")
        r.minsize(240, 200)
        r.protocol("WM_DELETE_WINDOW", self._close)
        self.fonts = {k: tkfont.Font(family="Segoe UI", size=v, weight="bold" if k in BOLD else "normal") for k, v in FONT_SIZES.items()}
        F = self.fonts
        self.wrapped = []

        self.bar = bar = tk.Frame(r, bg="white")
        bar.pack(side="bottom", fill="x", padx=14, pady=10)
        tk.Button(bar, text="Token", command=self.token_dialog, font=F["small"]).pack(side="left")
        tk.Button(bar, text="Replay a day", command=self.replay_dialog, font=F["small"]).pack(side="left", padx=6)
        tk.Button(bar, text="Test sound", command=self.sound.test, font=F["small"]).pack(side="left")
        self.back = tk.Button(bar, text="Back to live", command=self.stop_replay, font=F["small"])
        tk.Button(bar, text="Logs folder", command=lambda: os.startfile(self.logs.folder), font=F["small"]).pack(side="right")
        self.on_top = tk.BooleanVar(value=True)
        tk.Checkbutton(bar, text="On top", variable=self.on_top, bg="white", command=self._apply_top, font=F["small"]).pack(side="right", padx=6)
        self.test_var = tk.BooleanVar(value=self.args.test)
        self.test_box = tk.Checkbutton(r, text="Test mode: run on a day that is not weekly expiry (numbers only, for checking)",
                                       variable=self.test_var, bg="white", command=self._toggle_test, font=F["small"],
                                       justify="left", anchor="w")
        self.test_box.pack(side="bottom", anchor="w", padx=14, after=bar)
        self.wrapped.append(self.test_box)

        top = tk.Frame(r, bg="white")
        top.pack(fill="x", padx=14, pady=(12, 0))
        tk.Label(top, text="NIFTY OPTION ALARM", font=F["head"], bg="white").pack(side="left")
        self.mode = tk.Label(top, text="LIVE", font=F["badge"], fg="white", bg=GREEN, padx=8)
        self.mode.pack(side="right")
        self.contract = tk.Label(r, text="", font=F["body"], bg="white", fg=GREY, anchor="w", justify="left")
        self.contract.pack(fill="x", padx=14)

        self.ratio = tk.Label(r, text="--", font=F["big"], bg="white", fg=GREY)
        self.ratio.pack(pady=(6, 0))
        self.ratio_note = tk.Label(r, text=f"alarm ratio (alarm at {LIMIT:.2f})", font=F["body"], bg="white", fg=GREY)
        self.ratio_note.pack()

        self.banner = tk.Frame(r, bg=RED)
        self.banner_text = tk.Label(self.banner, text=ALARM_TEXT, font=F["banner"], fg="white", bg=RED)
        self.banner_text.pack(padx=10, pady=(10, 2))
        self.banner_hit = tk.Label(self.banner, text="", font=F["bold"], fg="white", bg=RED, justify="center")
        self.banner_hit.pack(pady=(0, 8))
        self.silence = tk.Button(self.banner, text="STOP SOUND", command=self.sound.stop_now, font=F["bold"],
                                 bg="white", fg=RED, padx=16)

        self.details = grid = tk.Frame(r, bg="white")
        grid.pack(fill="x", padx=24, pady=8)
        self.fields = {}
        names = ["Morning value (09:15-09:19)", "Value now (last 5 minutes)", "Minutes left to 15:30", "ATM strike",
                 "Call", "Put", "Highest ratio today"]
        for i, name in enumerate(names):
            tk.Label(grid, text=name, font=F["body"], bg="white", fg=GREY, anchor="w").grid(row=i, column=0, sticky="w", pady=1)
            value = tk.Label(grid, text="--", font=F["bold"], bg="white", anchor="e")
            value.grid(row=i, column=1, sticky="e", pady=1)
            self.fields[name] = value
        grid.columnconfigure(1, weight=1)

        self.message = tk.Label(r, text="", font=F["body"], bg="white", justify="left", anchor="w")
        self.message.pack(fill="x", padx=14)
        self.problem = tk.Label(r, text="", font=F["body"], bg="white", fg=RED, justify="left", anchor="w")
        self.problem.pack(fill="x", padx=14)
        self.updated = tk.Label(r, text="", font=F["small"], bg="white", fg=GREY, anchor="w", justify="left")
        self.updated.pack(fill="x", padx=14)
        self.wrapped += [self.contract, self.banner_text, self.banner_hit, self.message, self.problem, self.updated]

        self._apply_top()
        self._place_window()
        r.bind("<Configure>", self._on_configure)

    # ------------------------------------------------------------------------------------------ size
    def _place_window(self):
        """Natural size at first start; afterwards the size and place the user left it at."""
        r = self.root
        self._apply_scale(1.0, int(560 * r.winfo_fpixels("1i") / 96))
        r.update_idletasks()
        saved = str(self.settings.load().get("window") or "")
        geometry = f"{r.winfo_reqwidth()}x{r.winfo_reqheight()}"
        try:
            size, x, y = saved.split("+")[0], int(saved.split("+")[1]), int(saved.split("+")[2])
            w, h = (int(v) for v in size.split("x"))
            left, top = r.winfo_vrootx(), r.winfo_vrooty()
            if w >= 240 and h >= 200 and left - 50 <= x < left + r.winfo_vrootwidth() - 100 and top - 50 <= y < top + r.winfo_vrootheight() - 100:
                geometry = saved
        except (ValueError, IndexError):
            pass
        r.geometry(geometry)
        self._fitted = None
        self._fit_job = None
        self._layout_key = None

    def _apply_scale(self, scale: float, width: int):
        for name, size in FONT_SIZES.items():
            self.fonts[name].configure(size=max(6, round(size * scale)))
        wrap = max(120, width - int(40 * scale))
        for label in self.wrapped:
            label.configure(wraplength=wrap)

    def _on_configure(self, event):
        if event.widget is self.root and (event.width, event.height) != self._fitted:
            self._schedule_fit()

    def _schedule_fit(self):
        if self._fit_job is not None:
            self.root.after_cancel(self._fit_job)
        self._fit_job = self.root.after(120, self._fit)

    def _show_details(self, show: bool):
        if show and not self.details.winfo_ismapped():
            self.details.pack(fill="x", padx=24, pady=8, before=self.message)
        elif not show and self.details.winfo_ismapped():
            self.details.pack_forget()

    def _search(self, w: int, h: int, need_width: bool) -> float:
        r = self.root
        lo, hi = MIN_SCALE, 4.0
        for _ in range(10):
            mid = (lo + hi) / 2
            self._apply_scale(mid, w)
            r.update_idletasks()
            if (r.winfo_reqwidth() <= w or not need_width) and r.winfo_reqheight() <= h:
                lo = mid
            else:
                hi = mid
        return lo

    def _fit(self):
        """The biggest text that fits the window (any width and height the user drags it to)."""
        self._fit_job = None
        r = self.root
        w, h = r.winfo_width(), r.winfo_height()
        if w < 100 or h < 100:
            return
        self._show_details(True)
        lo = self._search(w, h, need_width=True)
        if lo <= MIN_SCALE + 0.01:                  # too narrow for everything: fit the height, let the sides crop
            lo = self._search(w, h, need_width=False)
        if lo < SMALL_SCALE:                        # small window: drop the detail rows, keep the ratio and banner big
            self._show_details(False)
            lo = self._search(w, h, need_width=True)
            if lo <= MIN_SCALE + 0.01:
                lo = self._search(w, h, need_width=False)
        self._apply_scale(lo, w)
        self._fitted = (w, h)

    def _apply_top(self):
        self.root.attributes("-topmost", bool(self.on_top.get()))

    def _toggle_test(self):
        self.engine.set_test_mode(bool(self.test_var.get()))

    # ------------------------------------------------------------------------------------------ refresh
    def _tick(self):
        try:
            if self.replay and self.replay.engine:
                self._show(self.replay.engine.snapshot(), "replay")
                live = self.engine.snapshot()
                if live.alarm_seq > self.seen_seq["live"]:
                    self.stop_replay()               # a real alarm always wins over a replay
            else:
                self._show(self.engine.snapshot(), "live")
        finally:
            self._tick_job = self.root.after(500, self._tick)

    def _show(self, s: Snapshot, which: str):
        if s.mode == "replay":
            self.mode.config(text=f"REPLAY {s.day}", bg=BLUE)
        elif s.mode == "test":
            self.mode.config(text="TEST MODE", bg=AMBER)
        else:
            self.mode.config(text="LIVE", bg=GREEN)
        day = datetime.strptime(s.day, "%Y-%m-%d").strftime("%a %d %b %Y") if s.day else ""
        expiry = datetime.strptime(s.expiry, "%Y-%m-%d").strftime("%d %b %Y") if s.expiry else "--"
        self.contract.config(text=f"{day}    NIFTY weekly contract expiring {expiry}")

        live = s.live_minute is not None
        ratio, minute = (s.live_ratio, s.live_minute) if live and s.live_ratio is not None else (s.ratio, s.minute)
        if ratio is not None:
            color = RED if ratio >= LIMIT else AMBER if ratio >= 1.2 else GREEN
            self.ratio.config(text=ratio_text(ratio), fg=color)
            if minute == s.live_minute:
                closed = f"{hhmm(s.minute)} closed {ratio_text(s.ratio)}" if s.ratio is not None else "updating"
                note = f"alarm ratio at {hhmm(minute)} LIVE, updating  ({closed}, alarm at {LIMIT:.2f})"
            else:
                note = f"alarm ratio at {hhmm(minute)}  (alarm at {LIMIT:.2f})"
            self.ratio_note.config(text=note)
        else:
            self.ratio.config(text="--", fg=GREY)
            self.ratio_note.config(text=f"alarm ratio (alarm at {LIMIT:.2f}), first one at 09:22")
        value_now, left = (s.live_value_now, s.live_left) if live and s.live_ratio is not None else (s.value_now, s.left)
        strike, ce, pe = (s.live_strike, s.live_ce, s.live_pe) if live else (s.strike, s.ce, s.pe)
        f = self.fields
        waiting = s.state in ("morning", "running") and s.morning is None
        f["Morning value (09:15-09:19)"].config(text=f"{s.morning:.1f}" if s.morning is not None else f"collecting ({s.morning_count} of 5)" if waiting else "--")
        f["Value now (last 5 minutes)"].config(text=f"{value_now:.1f}" if value_now is not None else "--")
        f["Minutes left to 15:30"].config(text=str(left) if left is not None else "--")
        f["ATM strike"].config(text=f"{strike:g}" if strike is not None else "--")
        f["Call"].config(text=f"{ce:.2f}" if ce is not None else "--")
        f["Put"].config(text=f"{pe:.2f}" if pe is not None else "--")
        f["Highest ratio today"].config(text=f"{ratio_text(s.highest[1])} at {hhmm(s.highest[0])}" if s.highest else "--")

        self.banner_text.config(text=ALARM_TEXT if s.mode != "test" else "TEST MODE, NOT A REAL ALARM (not expiry day)")
        if s.hit is not None:
            self.banner_hit.config(text=f"First reached {LIMIT:.1f} at {hhmm(s.hit.minute)} (ratio {ratio_text(s.hit.ratio)})." + "\n" + "Stays on till the end of the day.")
            if not self.banner.winfo_ismapped():
                self.banner.pack(fill="x", padx=14, pady=6, after=self.ratio_note)
        elif self.banner.winfo_ismapped():
            self.banner.pack_forget()
        if rings_now(s, self.seen_seq[which]):
            self.seen_seq[which] = s.alarm_seq
            self.sound.start()                           # test mode beeps too, so the sound can be checked
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)

        if self.sound.playing():
            if not self.silence.winfo_ismapped():
                self.silence.pack(pady=(4, 10))
        elif self.silence.winfo_ismapped():
            self.silence.pack_forget()
        self.message.config(text=s.message)
        self.problem.config(text=s.problem)
        parts = []
        if s.live_minute is not None:
            parts.append(f"{hhmm(s.live_minute)} live, read at {s.live_read}")
        if s.updated:
            parts.append(f"last closed: {s.updated}")
        self.updated.config(text="    ".join(parts))
        show_test = s.mode != "replay" and (s.state == "not_expiry" or self.test_var.get())
        if show_test and not self.test_box.winfo_ismapped():
            self.test_box.pack(side="bottom", anchor="w", padx=14, after=self.bar)
        elif not show_test and self.test_box.winfo_ismapped():
            self.test_box.pack_forget()
        key = (self.banner.winfo_ismapped(), self.test_box.winfo_ismapped(), self.back.winfo_ismapped(),
               self.silence.winfo_ismapped(),
               self.message.cget("text"), self.problem.cget("text"), self.banner_hit.cget("text"))
        if key != self._layout_key:
            self._layout_key = key
            self._schedule_fit()

    # ------------------------------------------------------------------------------------------ replay
    def start_replay(self, path: str, day: str, speed: float):
        self.stop_replay()
        self.seen_seq["replay"] = 0
        self.replay = ReplayWorker(path, day, speed, on_ready=lambda e: None,
                                   on_error=lambda msg: self.root.after(0, lambda: self._replay_failed(msg)))
        self.replay.start()
        self.back.pack(side="left")

    def _replay_failed(self, msg):
        self.stop_replay()
        messagebox.showerror(TITLE, f"Replay could not start: {msg}")

    def stop_replay(self):
        if self.replay:
            self.replay.stop.set()
            self.replay = None
            self.sound.stop_now()
        if self.back.winfo_ismapped():
            self.back.pack_forget()

    def replay_dialog(self):
        w = tk.Toplevel(self.root)
        w.title("Replay a past day")
        w.attributes("-topmost", True)
        w.grab_set()
        default = bundled("replay_test_days.csv")
        path = tk.StringVar(value=str(default) if default.exists() else "")
        day = tk.StringVar(value="2026-09-22")
        speed = tk.StringVar(value="30")
        tk.Label(w, text="Day file (NIFTY_GIFT_SYNTH csv; the built-in file has 22 Sep 2026 and 1 Dec 2026)").grid(row=0, column=0, columnspan=3, sticky="w", padx=10, pady=(10, 2))
        tk.Entry(w, textvariable=path, width=60).grid(row=1, column=0, columnspan=2, padx=10, sticky="we")
        tk.Button(w, text="Browse", command=lambda: path.set(filedialog.askopenfilename(parent=w, filetypes=[("CSV", "*.csv")]) or path.get())).grid(row=1, column=2, padx=(0, 10))
        tk.Label(w, text="Day (YYYY-MM-DD)").grid(row=2, column=0, sticky="w", padx=10, pady=6)
        tk.Entry(w, textvariable=day, width=14).grid(row=2, column=1, sticky="w")
        tk.Label(w, text="Minutes per second").grid(row=3, column=0, sticky="w", padx=10)
        ttk.Combobox(w, textvariable=speed, values=["5", "15", "30", "60", "120"], width=6, state="readonly").grid(row=3, column=1, sticky="w")

        def go():
            try:
                datetime.strptime(day.get().strip(), "%Y-%m-%d")
            except ValueError:
                messagebox.showerror(TITLE, "Type the day as YYYY-MM-DD, for example 2026-09-22", parent=w)
                return
            if not Path(path.get()).exists():
                messagebox.showerror(TITLE, "That file was not found", parent=w)
                return
            w.destroy()
            self.start_replay(path.get(), day.get().strip(), float(speed.get()))

        tk.Button(w, text="Play", command=go, width=10).grid(row=4, column=1, sticky="w", pady=10)

    # ------------------------------------------------------------------------------------------ token dialog
    def token_dialog(self):
        w = tk.Toplevel(self.root)
        w.title("Token")
        w.attributes("-topmost", True)
        w.grab_set()
        saved = self.settings.load()
        how = tk.StringVar(value="paste" if saved.get("token") and not saved.get("token_file") else "file")
        token = tk.StringVar()
        path = tk.StringVar(value=saved.get("token_file", "") or str(self.settings.default_file()))
        tk.Label(w, text="Market data only. An Upstox Analytics token (read-only, about 1 year) is the easiest.",
                 wraplength=int(460 * w.winfo_fpixels("1i") / 96), justify="left").grid(row=0, column=0, columnspan=3, sticky="w", padx=10, pady=(10, 6))
        tk.Radiobutton(w, text="Paste the token (saved encrypted on this PC)", variable=how, value="paste").grid(row=1, column=0, columnspan=3, sticky="w", padx=10)
        tk.Entry(w, textvariable=token, show="*", width=58).grid(row=2, column=0, columnspan=3, padx=28, sticky="we")
        tk.Radiobutton(w, text="Read the token from a file (other code writes it every morning)", variable=how, value="file").grid(row=3, column=0, columnspan=3, sticky="w", padx=10, pady=(8, 0))
        tk.Entry(w, textvariable=path, width=48).grid(row=4, column=0, columnspan=2, padx=28, sticky="we")
        tk.Button(w, text="Browse", command=lambda: path.set(filedialog.askopenfilename(parent=w) or path.get())).grid(row=4, column=2, padx=(0, 10))
        result = tk.Label(w, text="", wraplength=int(460 * w.winfo_fpixels("1i") / 96), justify="left")
        result.grid(row=6, column=0, columnspan=3, sticky="w", padx=10)

        def chosen() -> str:
            if how.get() == "paste":
                return token.get().strip() or (self.settings.token() if not saved.get("token_file") else "")
            from store import read_token_file
            return read_token_file(Path(path.get()))

        def check():
            value = chosen()
            result.config(text="Checking with Upstox...", fg=GREY)

            def work():
                try:
                    price = Upstox(value).spot()
                    text, color = f"Token works. NIFTY {price:,.2f}", GREEN
                except (TokenError, FeedError) as exc:
                    text, color = str(exc), RED
                self.root.after(0, lambda: result.config(text=text, fg=color))
            threading.Thread(target=work, daemon=True).start()

        def save():
            if how.get() == "paste":
                if not token.get().strip():
                    messagebox.showerror(TITLE, "Paste the token first", parent=w)
                    return
                self.settings.save_token(token.get())
            else:
                if not Path(path.get()).exists():
                    messagebox.showerror(TITLE, "That file was not found", parent=w)
                    return
                self.settings.save_token_file(path.get())
            self.engine.reconnect()
            w.destroy()

        buttons = tk.Frame(w)
        buttons.grid(row=5, column=0, columnspan=3, pady=10)
        tk.Button(buttons, text="Check", command=check, width=10).pack(side="left", padx=4)
        tk.Button(buttons, text="Save", command=save, width=10).pack(side="left", padx=4)

    # ------------------------------------------------------------------------------------------ close
    def _close(self):
        s = self.engine.snapshot()
        if s.state in ("morning", "running", "before_open") and s.mode == "live":
            if not messagebox.askokcancel(TITLE, "Today is weekly expiry. Close the option alarm?"):
                return
        try:
            self.settings.save_value("window", self.root.geometry())
        except OSError:
            pass
        self.sound.stop_now()
        self.worker.stop.set()
        self.stop_replay()
        for job in (self._tick_job, self._fit_job):
            if job is not None:
                self.root.after_cancel(job)
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description=TITLE)
    parser.add_argument("--test", action="store_true", help="run on a day that is not weekly expiry")
    parser.add_argument("--replay", help="NIFTY_GIFT_SYNTH csv to replay, or 'builtin' for 22 Sep and 1 Dec 2026")
    parser.add_argument("--date", default="2026-09-22", help="day to replay, YYYY-MM-DD")
    parser.add_argument("--speed", type=float, default=30.0, help="replay minutes per second")
    args = parser.parse_args()
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    root = tk.Tk()
    App(root, args)
    root.mainloop()


if __name__ == "__main__":
    main()

"""Backtest queue and result storage."""
from __future__ import annotations

import json
import shutil
import sqlite3
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Dict, List, Optional

import pandas as pd

from .config import load_settings, results_dir, runtime_dir
from .engine import BacktestCancelled, run_backtest
from .marketdata import DataNotFound, discover
from .metrics import period_table
from .strategy_spec import parse_strategy

_lock = threading.Lock()
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="backtest")
_progress: Dict[int, Dict[str, Any]] = {}
_cancel: Dict[int, threading.Event] = {}
KINDS = ("daily", "trades", "legs", "skips")


def _db() -> sqlite3.Connection:
    con = sqlite3.connect(runtime_dir() / "app.db", timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE IF NOT EXISTS backtests (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
        finished_at TEXT, params_json TEXT NOT NULL, metrics_json TEXT, error_json TEXT)""")
    return con


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def recover_interrupted() -> None:
    with _db() as con:
        con.execute("UPDATE backtests SET status='failed', error_json=?, finished_at=? WHERE status IN ('queued','running')",
                    (json.dumps({"message": "The app was closed before this backtest finished."}), _now()))


def quick_data_check(symbols: List[str]) -> None:
    options, spot = discover("options")[0], discover("spot")[0]
    missing = []
    for symbol in symbols:
        if not options.get(symbol):
            missing.append(f"{symbol} option candles in data/options")
        if not spot.get(symbol):
            missing.append(f"{symbol} spot candles in data/spot")
    if missing:
        raise DataNotFound("Data not found", missing)


def submit(strategy: dict, date_from: str, date_to: str, symbols: Optional[List[str]], rates: Optional[dict]) -> int:
    spec = parse_strategy(strategy)
    chosen = symbols or [item.symbol for item in spec.symbols]
    quick_data_check(chosen)
    params = {"strategy": strategy, "date_from": date_from, "date_to": date_to, "symbols": chosen,
              "cost_rates": rates or load_settings()["cost_rates"]}
    with _db() as con:
        job = con.execute("INSERT INTO backtests (name, status, created_at, params_json) VALUES (?, 'queued', ?, ?)",
                          (spec.name, _now(), json.dumps(params))).lastrowid
    _progress[job] = {"done": 0, "total": 1, "message": "Queued"}
    _cancel[job] = threading.Event()
    _executor.submit(_run, job, params)
    return job


def _finish(job: int, status: str, metrics: Optional[dict] = None, error: Optional[dict] = None) -> None:
    with _db() as con:
        con.execute("UPDATE backtests SET status=?, finished_at=?, metrics_json=?, error_json=? WHERE id=?",
                    (status, _now(), json.dumps(metrics) if metrics else None, json.dumps(error) if error else None, job))
    _progress.pop(job, None)
    _cancel.pop(job, None)


def _run(job: int, params: dict) -> None:
    stop = _cancel[job]
    if stop.is_set():
        _finish(job, "cancelled")
        return
    with _db() as con:
        con.execute("UPDATE backtests SET status='running' WHERE id=?", (job,))

    def progress(done: int, total: int, message: str) -> None:
        _progress[job] = {"done": done, "total": total, "message": message}

    try:
        result = run_backtest(params["strategy"], params["date_from"], params["date_to"], params["symbols"], params["cost_rates"], progress, stop.is_set)
        folder = results_dir() / str(job)
        folder.mkdir(parents=True, exist_ok=True)
        for kind in KINDS:
            result[kind].to_parquet(folder / f"{kind}.parquet", index=False)
        _finish(job, "done", result["metrics"])
    except BacktestCancelled:
        _finish(job, "cancelled")
    except DataNotFound as exc:
        _finish(job, "data_not_found", error={"message": exc.message, "missing": exc.missing})
    except ValueError as exc:
        _finish(job, "failed", error={"message": str(exc)})
    except Exception as exc:  # report the failure on the run instead of losing it
        _finish(job, "failed", error={"message": f"{type(exc).__name__}: {exc}", "detail": traceback.format_exc(limit=6)})


def cancel(job: int) -> bool:
    event = _cancel.get(job)
    if event is None:
        return False
    event.set()
    return True


def _row(row: sqlite3.Row) -> Dict[str, Any]:
    params = json.loads(row["params_json"])
    return {"id": row["id"], "name": row["name"], "status": row["status"], "created_at": row["created_at"], "finished_at": row["finished_at"],
            "date_from": params["date_from"], "date_to": params["date_to"], "symbols": params["symbols"],
            "metrics": json.loads(row["metrics_json"]) if row["metrics_json"] else None,
            "error": json.loads(row["error_json"]) if row["error_json"] else None, "progress": _progress.get(row["id"])}


def list_jobs(limit: int = 200) -> List[Dict[str, Any]]:
    with _db() as con:
        return [_row(r) for r in con.execute("SELECT * FROM backtests ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]


def get_job(job: int) -> Optional[Dict[str, Any]]:
    with _db() as con:
        row = con.execute("SELECT * FROM backtests WHERE id=?", (job,)).fetchone()
    return _row(row) if row else None


def job_params(job: int) -> Optional[Dict[str, Any]]:
    with _db() as con:
        row = con.execute("SELECT params_json FROM backtests WHERE id=?", (job,)).fetchone()
    return json.loads(row["params_json"]) if row else None


def read_frame(job: int, kind: str) -> pd.DataFrame:
    if kind not in KINDS:
        raise KeyError(kind)
    path = results_dir() / str(job) / f"{kind}.parquet"
    return pd.read_parquet(path) if path.exists() else pd.DataFrame()


def periods(job: int) -> Dict[str, list]:
    return period_table(read_frame(job, "daily"))


def delete_job(job: int) -> bool:
    current = get_job(job)
    if current is None or current["status"] in ("queued", "running"):
        return False
    with _db() as con:
        con.execute("DELETE FROM backtests WHERE id=?", (job,))
    shutil.rmtree(results_dir() / str(job), ignore_errors=True)
    return True

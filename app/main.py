"""FastAPI application. Run with: python -m app.main"""
from __future__ import annotations

import io
import itertools
from datetime import date
import math
import os
import re
import threading
import time
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import pandas as pd
import uvicorn
import asyncio
import re

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__, algo_backtest, algos, analytics, code_runner, instrument_file, jobs, legs, manual, marketdata, network, paper, readymade, secure_store, strategy_library
from .brokers import AuthError, BrokerError, create_broker
from .config import DEFAULT_COST_RATES, PROJECT_ROOT, instruments, load_settings, save_settings
from .costs import validate_rates
from .marketdata import DataNotFound
from .strategy_spec import SpecError, parse_strategy

WEB_DIR = PROJECT_ROOT / "web"
PUBLIC_PATHS = {"/login", "/api/access", "/static/app.css"}
manager = paper.ForwardManager()


@asynccontextmanager
async def lifespan(_: FastAPI):
    jobs.recover_interrupted()
    manager.start()
    yield
    manager.shutdown()


app = FastAPI(title="Quant Terminal", version=__version__, lifespan=lifespan)


def access_problem(headers, client_ip: str, cookies, path: str) -> Optional[str]:
    """None when allowed, 'address' for a foreign host or origin, 'key' when the access key is needed."""
    allowed = network.allowed_hosts()
    origin = headers.get("origin")
    if network.host_name(headers.get("host") or "") not in allowed or (origin and (urlparse(origin).hostname or "").lower() not in allowed):
        return "address"
    if path in PUBLIC_PATHS or network.is_this_computer(client_ip) or network.cookie_is_valid(cookies.get(network.COOKIE, "")):
        return None
    return "key"


@app.middleware("http")
async def network_guard(request: Request, call_next):
    """This computer is trusted. Any other device must first enter the access key."""
    problem = access_problem(request.headers, request.client.host if request.client else "", request.cookies, request.url.path)
    if problem == "address":
        return JSONResponse({"detail": "This address is not allowed"}, status_code=403)
    if problem is None:
        return await call_next(request)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"code": "ACCESS_KEY_REQUIRED", "detail": "Enter the access key to continue"}, status_code=401)
    return RedirectResponse("/login", status_code=303)


@app.middleware("http")
async def check_page_for_changes(request: Request, call_next):
    """The page, its script and its styles are checked with the server on every load (an unchanged file is a quick
    304), so after an update the browser never keeps running an old copy from its cache."""
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.exception_handler(DataNotFound)
async def data_not_found(_: Request, exc: DataNotFound):
    return JSONResponse({"code": "DATA_NOT_FOUND", "detail": exc.message, "missing": exc.missing}, status_code=409)


@app.exception_handler(SpecError)
async def spec_error(_: Request, exc: SpecError):
    return JSONResponse({"code": "INVALID_STRATEGY", "detail": str(exc)}, status_code=422)


@app.exception_handler(instrument_file.InstrumentFileError)
async def instrument_error(_: Request, exc: instrument_file.InstrumentFileError):
    return JSONResponse({"code": "INSTRUMENT_FILE", "detail": str(exc)}, status_code=409)


@app.exception_handler(code_runner.CodeError)
async def code_error(_: Request, exc: code_runner.CodeError):
    return JSONResponse({"code": "CODE_ERROR", "detail": str(exc)}, status_code=422)


@app.exception_handler(AuthError)
async def auth_error(_: Request, exc: AuthError):
    return JSONResponse({"code": "BROKER_AUTH", "detail": str(exc)}, status_code=400)


@app.exception_handler(BrokerError)
async def broker_error(_: Request, exc: BrokerError):
    return JSONResponse({"code": "BROKER_ERROR", "detail": str(exc)}, status_code=502)


def _records(frame: pd.DataFrame, offset: int = 0, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    part = frame.iloc[offset: None if limit is None else offset + limit]
    rows = part.astype(object).where(part.notna(), None).to_dict("records")
    return [{k: (None if isinstance(v, float) and not math.isfinite(v) else v) for k, v in row.items()} for row in rows]


class BacktestRequest(BaseModel):
    strategy_id: str = Field(min_length=1)
    date_from: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    date_to: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    symbols: Optional[List[str]] = None


class ForwardRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    broker: str
    strategy: Dict[str, Any]
    symbols: Optional[List[str]] = None
    strategy_id: Optional[str] = Field(None, max_length=200)
    catch_up: bool = False          # fill today's entries, stops and exits from the open, from one-minute candles


class StrategyRequest(BaseModel):
    strategy: Dict[str, Any]


class CodeRequest(BaseModel):
    name: str = Field(min_length=1, max_length=70)
    source: str


@app.get("/api/status")
def status() -> Dict[str, Any]:
    return {"version": __version__, "data": marketdata.catalog(), "mode": "paper"}


@app.get("/api/code")
def code_files() -> Dict[str, Any]:
    return {"languages": code_runner.languages(), "files": code_runner.list_code()}


@app.get("/api/code/templates/{language}")
def code_template(language: str) -> Dict[str, str]:
    return {"source": code_runner.template(language)}


@app.get("/api/code/files/{name}")
def code_file(name: str) -> Dict[str, str]:
    return {"name": name, "source": code_runner.read_code(name)}


@app.post("/api/code/files")
def save_code_file(body: CodeRequest) -> Dict[str, str]:
    return {"file": code_runner.save_code(body.name, body.source)}


@app.post("/api/code/files/{name}/check")
def check_code_file(name: str) -> Dict[str, Any]:
    return code_runner.check_code(name)


@app.delete("/api/code/files/{name}")
def delete_code_file(name: str) -> Dict[str, bool]:
    code_runner.delete_code(name)
    return {"deleted": True}


@app.get("/api/data/catalog")
def data_catalog() -> Dict[str, Any]:
    return marketdata.catalog()


@app.post("/api/data/prepare/{symbol}")
def data_prepare(symbol: str) -> Dict[str, Any]:
    if symbol not in {item["symbol"] for item in marketdata.catalog()["symbols"]}:
        raise HTTPException(404, "Unknown symbol")
    manifest = marketdata.prepare_symbol(symbol, force=True)
    return {"symbol": symbol, "status": manifest["status"], "issues": manifest["issues"]}


@app.get("/api/strategies")
def strategies() -> List[Dict[str, Any]]:
    return strategy_library.list_strategies()


@app.get("/api/strategies/{identifier:path}")
def strategy(identifier: str) -> Dict[str, Any]:
    document = strategy_library.get_strategy(identifier)
    parse_strategy(document)
    return document


@app.post("/api/strategies/validate")
def validate_strategy(body: StrategyRequest) -> Dict[str, Any]:
    spec = parse_strategy(body.strategy)
    return {"valid": True, "name": spec.name, "symbols": [s.symbol for s in spec.symbols], "entries_per_day": sum(len(g.times) for g in spec.groups)}


class StrategyUpload(BaseModel):
    filename: str = Field(min_length=1, max_length=200)
    strategy: Dict[str, Any]


@app.post("/api/strategies/upload")
def upload_strategy(body: StrategyUpload) -> Dict[str, Any]:
    return strategy_library.import_file(body.filename, body.strategy)


@app.post("/api/strategies")
def save_strategy(body: StrategyRequest) -> Dict[str, Any]:
    return strategy_library.save_strategy(body.strategy)


@app.post("/api/backtests")
def create_backtest(body: BacktestRequest) -> Dict[str, Any]:
    if body.date_from > body.date_to:
        raise HTTPException(422, "From date must not be after To date")
    strategy = strategy_library.get_strategy(body.strategy_id)
    return {"id": jobs.submit(strategy, body.date_from, body.date_to, body.symbols, None)}


@app.get("/api/backtests")
def backtests() -> List[Dict[str, Any]]:
    return jobs.list_jobs()


def _job(job_id: int) -> Dict[str, Any]:
    job = jobs.get_job(job_id)
    if job is None:
        raise HTTPException(404, "Backtest was not found")
    return job


@app.get("/api/backtests/{job_id}")
def backtest(job_id: int) -> Dict[str, Any]:
    job = _job(job_id)
    if job["status"] == "done":
        job["daily"] = _records(jobs.read_frame(job_id, "daily"))
        job["periods"] = jobs.periods(job_id)
        skips = jobs.read_frame(job_id, "skips")
        job["skip_counts"] = skips["reason"].value_counts().to_dict() if not skips.empty else {}
    return job


@app.get("/api/backtests/{job_id}/trades")
def backtest_trades(job_id: int, offset: int = 0, limit: int = 100) -> Dict[str, Any]:
    _job(job_id)
    frame = jobs.read_frame(job_id, "trades")
    return {"total": len(frame), "rows": _records(frame, max(offset, 0), min(max(limit, 1), 500))}


@app.get("/api/backtests/{job_id}/export/{kind}.csv")
def backtest_export(job_id: int, kind: str):
    _job(job_id)
    if kind not in jobs.KINDS:
        raise HTTPException(404, "Unknown export")
    buffer = io.StringIO()
    jobs.read_frame(job_id, kind).to_csv(buffer, index=False)
    buffer.seek(0)
    return StreamingResponse(iter([buffer.getvalue()]), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="backtest_{job_id}_{kind}.csv"'})


XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _excel(content: bytes, name: str) -> Response:
    slug = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_") or "report"
    return Response(content, media_type=XLSX, headers={"Content-Disposition": f'attachment; filename="{slug}.xlsx"'})


def _html(content: bytes, name: str) -> Response:
    slug = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_") or "report"
    return Response(content, media_type="text/html; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{slug}.html"'})


def _backtest_report(job_id: int, fmt: str) -> Response:
    from .report import build_html_report, build_report

    job = _job(job_id)
    if job["status"] != "done":
        raise HTTPException(409, "The report is ready when the backtest has finished")
    params = jobs.job_params(job_id)
    strategy = params["strategy"]
    rates = params.get("cost_rates") or {}
    metrics = job["metrics"] or {}
    info = [("Run", f"#{job_id}"), ("Instruments", ", ".join(job["symbols"])), ("Dates asked", f"{job['date_from']} → {job['date_to']}"),
            ("Finished", (job["finished_at"] or "").replace("T", " ")),
            ("Capital", f"average ₹{metrics['capital']:,.0f}" if metrics.get("capital") else "not set"),
            ("Margin basis", "Estimated from open legs (the strategy sets no margin)" if metrics.get("margin_basis") == "estimated" else "Strategy margin settings"),
            ("Risk-free rate (Sharpe/Sortino)", f"{strategy.get('risk_free_pct', 6.0):g}%")]
    info += [(f"{segment.replace('_', ' ').capitalize()} cost buy / sell %", f"{values.get('buy')} / {values.get('sell')}") for segment, values in rates.items()]
    builder = build_html_report if fmt == "html" else build_report
    content = builder(f"{job['name']} · run #{job_id}", "Backtest report", info, strategy, jobs.read_frame(job_id, "daily"), jobs.read_frame(job_id, "trades"),
                      jobs.read_frame(job_id, "legs"), strategy.get("risk_free_pct", 6.0), metrics=job["metrics"],
                      extra_sheets={"Skipped entries": jobs.read_frame(job_id, "skips")})
    name = f"{job['name']}_backtest_{job_id}"
    return _html(content, name) if fmt == "html" else _excel(content, name)


@app.get("/api/backtests/{job_id}/report.xlsx")
def backtest_report(job_id: int) -> Response:
    """Excel report: summary with charts, daily, trades, legs, monthly, weekly, yearly and parameters."""
    return _backtest_report(job_id, "xlsx")


@app.get("/api/backtests/{job_id}/report.html")
def backtest_report_html(job_id: int) -> Response:
    """The same report as one HTML page that opens offline in any browser."""
    return _backtest_report(job_id, "html")


@app.post("/api/backtests/{job_id}/cancel")
def backtest_cancel(job_id: int) -> Dict[str, Any]:
    _job(job_id)
    return {"cancelled": jobs.cancel(job_id)}


@app.delete("/api/backtests/{job_id}")
def backtest_delete(job_id: int) -> Dict[str, Any]:
    _job(job_id)
    if not jobs.delete_job(job_id):
        raise HTTPException(409, "Cancel this backtest before deleting it")
    return {"deleted": True}


@app.get("/api/settings")
def settings() -> Dict[str, Any]:
    return {**load_settings(), "default_cost_rates": DEFAULT_COST_RATES}


@app.put("/api/settings")
def update_settings(body: Dict[str, Any]) -> Dict[str, Any]:
    update: Dict[str, Any] = {}
    if "cost_rates" in body:
        try:
            update["cost_rates"] = validate_rates(body["cost_rates"])
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
    if "forward" in body:
        broker = body["forward"].get("broker", load_settings()["forward"]["broker"])
        if broker not in secure_store.BROKERS:
            raise HTTPException(422, "Unknown broker")
        update["forward"] = {"broker": broker}
    return {**save_settings(update), "default_cost_rates": DEFAULT_COST_RATES}


@app.get("/api/brokers")
def brokers() -> Dict[str, Any]:
    return {"selected": load_settings()["forward"]["broker"], "brokers": secure_store.describe_all()}


@app.put("/api/brokers/{broker}")
def save_broker(broker: str, body: Dict[str, Any]) -> Dict[str, Any]:
    try:
        saved = secure_store.save(broker, body)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    save_settings({"forward": {"broker": broker}})
    manager.forget_broker(broker)
    return saved


@app.delete("/api/brokers/{broker}")
def delete_broker(broker: str) -> Dict[str, Any]:
    try:
        secure_store.clear(broker)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    manager.forget_broker(broker)
    return secure_store.describe(broker)


@app.post("/api/brokers/{broker}/test")
def test_broker(broker: str) -> Dict[str, Any]:
    if broker not in secure_store.BROKERS:
        raise HTTPException(404, "Unknown broker")
    client = create_broker(broker, secure_store.credentials(broker))
    try:
        return {"ok": True, "message": client.test_connection()}
    finally:
        client.close()


@app.post("/api/forward")
def create_forward(body: ForwardRequest) -> Dict[str, Any]:
    if body.broker not in secure_store.BROKERS:
        raise HTTPException(422, "Unknown broker")
    spec = parse_strategy(body.strategy)
    symbols = body.symbols or [s.symbol for s in spec.symbols]
    if not symbols or set(symbols) - set(instruments()):
        raise HTTPException(422, "Choose at least one configured instrument")
    if spec.code:
        code_runner.build(spec.code.file)
    return {"id": manager.create(body.name.strip(), body.broker, body.strategy, symbols, load_settings()["cost_rates"], body.strategy_id, catch_up=body.catch_up)}


class ManualForwardRequest(BaseModel):
    template: str = Field(min_length=1, max_length=60)
    broker: str
    symbols: List[str] = Field(min_length=1)
    name: Optional[str] = Field(None, max_length=80)
    entry_time: str = Field("09:20", pattern=r"^\d{2}:\d{2}$")
    exit_mode: str = "expiry"
    exit_time: str = Field("15:30", pattern=r"^\d{2}:\d{2}$")
    lots: float = Field(1, gt=0)
    capital: float = Field(200000, gt=0)
    distance: Optional[int] = None
    delta: Optional[float] = None
    entry_dte: List[int] = Field(default_factory=lambda: [0])
    expiry: str = "current_week"
    stop_loss: Optional[float] = Field(None, ge=0)
    target_pct: Optional[float] = Field(None, ge=0)
    delta_exit_multiple: Optional[float] = None


@app.get("/api/forward/templates")
def forward_templates() -> List[Dict[str, Any]]:
    return manual.describe()


@app.post("/api/forward/manual")
def create_manual_forward(body: ManualForwardRequest) -> Dict[str, Any]:
    """Start a paper forward test from a ready-made structure without saving a strategy file."""
    if body.broker not in secure_store.BROKERS:
        raise HTTPException(422, "Unknown broker")
    if set(body.symbols) - set(instruments()):
        raise HTTPException(422, "Choose at least one configured instrument")
    options = body.model_dump(exclude={"template", "broker", "symbols"})
    document = manual.build(body.template, body.symbols, **options)
    strategy = document["strategy"]
    return {"id": manager.create(strategy["name"], body.broker, strategy, list(body.symbols), load_settings()["cost_rates"], None)}


class LegPick(BaseModel):
    key: str = Field(min_length=1, max_length=80)
    action: str
    lots: float = Field(gt=0)


class LegTradeRequest(BaseModel):
    legs: List[LegPick] = Field(min_length=1, max_length=legs.MAX_LEGS)
    name: Optional[str] = Field(None, max_length=80)
    stop_loss: Optional[float] = None
    target: Optional[float] = None
    exit_time: Optional[str] = Field(None, max_length=5)
    capital: Optional[float] = None
    broker: Optional[str] = None


class QuoteRequest(BaseModel):
    keys: List[str] = Field(min_length=1, max_length=40)
    broker: Optional[str] = None


def _leg_broker(name: Optional[str] = None) -> str:
    """The broker whose instrument file and live feed the leg builder uses: the one selected in Settings unless named."""
    broker = name or load_settings()["forward"]["broker"]
    if broker not in instrument_file.SOURCES:
        raise HTTPException(422, "Unknown broker")
    return broker


def _broker_ready(broker: str) -> None:
    if not secure_store.describe(broker).get("configured"):
        label = instrument_file.SOURCES[broker][0]
        raise HTTPException(409, f"Live prices need your {label} settings. Save them in Settings first.")


@app.get("/api/instruments")
def instrument_status(broker: Optional[str] = None) -> Dict[str, Any]:
    return instrument_file.status(_leg_broker(broker))


@app.post("/api/instruments/refresh")
def instrument_refresh(broker: Optional[str] = None) -> Dict[str, Any]:
    """Download the broker's latest public instrument file and delete the previous one."""
    return instrument_file.refresh(_leg_broker(broker))


@app.get("/api/instruments/symbols")
def instrument_symbols(segment: str, broker: Optional[str] = None) -> List[Dict[str, Any]]:
    return instrument_file.symbols(segment, broker=_leg_broker(broker))


@app.get("/api/instruments/contracts")
def instrument_contracts(segment: str, underlying: str, type: str = "", expiry: str = "", broker: Optional[str] = None) -> Dict[str, Any]:
    return instrument_file.contracts(segment, underlying, type, expiry, broker=_leg_broker(broker))


@app.get("/api/instruments/search")
def instrument_search(q: str = "", segment: str = "", type: str = "", expiry: str = "", limit: int = 60, broker: Optional[str] = None) -> Dict[str, Any]:
    return instrument_file.search(q, segment, type, expiry, limit, broker=_leg_broker(broker))


@app.post("/api/quotes")
def live_quotes(body: QuoteRequest) -> Dict[str, Any]:
    """Latest bid, ask and LTP of instruments, streamed from the broker feed. Read-only: nothing is ordered."""
    broker = _leg_broker(body.broker)
    _broker_ready(broker)
    return {"quotes": manager.watch(broker, body.keys, owner="quotes:rest")}


_QUOTE_PAGES = itertools.count(1)


@app.websocket("/api/quotes/live")
async def quotes_live(websocket: WebSocket) -> None:
    """Leg builder prices. The page sends {"broker", "keys"}; every tick that changes them is pushed straight back."""
    if access_problem(websocket.headers, websocket.client.host if websocket.client else "", websocket.cookies, websocket.url.path):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    wanted: Dict[str, Any] = {"broker": None, "keys": []}
    owner = f"quotes:{next(_QUOTE_PAGES)}"        # this page's own subscriptions, released when it closes

    async def listen() -> None:
        while True:
            message = await websocket.receive_json()
            keys = [str(k) for k in (message.get("keys") or [])][:40]
            broker = message.get("broker") or load_settings()["forward"]["broker"]
            if broker not in instrument_file.SOURCES:
                await websocket.send_json({"error": "Unknown broker"})
                continue
            if not secure_store.describe(broker).get("configured"):
                await websocket.send_json({"error": f"Live prices need your {instrument_file.SOURCES[broker][0]} settings. Save them in Settings first."})
                continue
            try:
                if wanted["broker"] and wanted["broker"] != broker:
                    manager.release(owner)
                await asyncio.to_thread(manager.watch, broker, keys, owner)
            except (AuthError, BrokerError) as exc:
                await websocket.send_json({"error": str(exc)})
                continue
            wanted.update(broker=broker, keys=keys)

    listener = asyncio.create_task(listen())
    last, version = None, -1
    try:
        while not listener.done():
            version = await asyncio.to_thread(manager.wait_change, version, 0.5)
            if wanted["broker"] and wanted["keys"]:
                quotes = manager.quotes_for(wanted["broker"], wanted["keys"])
                error = manager.feed_message(wanted["broker"])
                payload = {"quotes": quotes, "feed": manager.feed_state(wanted["broker"]), "error": error}
                if payload != last:
                    await websocket.send_json(payload)
                    last = payload
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        listener.cancel()
        manager.release(owner)


class ReadymadeRequest(BaseModel):
    template: str = Field(min_length=1, max_length=60)
    segment: str
    underlying: str
    expiry: str = ""
    spot: float = Field(gt=0)
    width: Optional[float] = None
    hedge: Optional[float] = None
    shift: int = 0
    multiplier: int = Field(1, ge=1, le=100)
    broker: Optional[str] = None


class AnalysePick(BaseModel):
    key: str = Field(min_length=1, max_length=80)
    action: str
    lots: float = Field(gt=0)
    price: float = Field(ge=0)


class AnalyseRequest(BaseModel):
    legs: List[AnalysePick] = Field(min_length=1, max_length=legs.MAX_LEGS)
    spot: float = Field(gt=0)
    forward: Optional[float] = None
    broker: Optional[str] = None


@app.get("/api/readymade")
def readymade_list() -> Dict[str, Any]:
    return {"categories": readymade.CATEGORIES, "strategies": readymade.describe()}


@app.post("/api/readymade/build")
def readymade_build(body: ReadymadeRequest) -> Dict[str, Any]:
    """The exact legs a ready-made strategy would execute on this instrument and expiry, at today's ATM."""
    return readymade.build(body.template, body.segment, body.underlying, body.expiry, body.spot, width=body.width, hedge=body.hedge,
                           shift=body.shift, multiplier=body.multiplier, broker=_leg_broker(body.broker))


@app.post("/api/analyse")
def analyse_legs(body: AnalyseRequest) -> Dict[str, Any]:
    """Max profit, max loss, breakevens, POP, margin and the payoff graph for the legs in the leg builder."""
    broker = _leg_broker(body.broker)
    found = instrument_file.lookup((pick.key for pick in body.legs), broker=broker)
    rows = []
    for number, pick in enumerate(body.legs, 1):
        row = found.get(pick.key)
        if row is None:
            raise HTTPException(422, f"Leg {number} is not in the instrument file")
        if pick.action not in ("BUY", "SELL"):
            raise HTTPException(422, f"Leg {number}: action must be BUY or SELL")
        rows.append({"action": pick.action, "type": row["type"], "strike": float(row["strike"]), "expiry": row["expiry"], "segment": row["segment"],
                     "qty": pick.lots * float(row["units_per_lot"]), "lots": pick.lots, "price": pick.price, "underlying": row["underlying"],
                     "underlying_type": row["underlying_type"]})
    if any(r["type"] == "EQ" for r in rows):
        raise HTTPException(422, "Analysis covers options and futures. Remove equity legs to see it.")
    try:
        return analytics.analyse(rows, body.spot, manager.clock(), body.forward)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@app.post("/api/forward/legs")
def create_leg_trade(body: LegTradeRequest) -> Dict[str, Any]:
    """Execute hand-picked legs as a paper trade on live prices. No order is sent to the broker."""
    broker = _leg_broker(body.broker)
    _broker_ready(broker)
    found = instrument_file.lookup((pick.key for pick in body.legs), broker=broker)
    plan = legs.build_plan(body.name or "", [pick.model_dump() for pick in body.legs], found, stop_loss=body.stop_loss, target=body.target,
                           exit_time=body.exit_time or None, capital=body.capital, today=manager.clock().date().isoformat(), now=manager.clock())
    plan["broker"] = broker
    session_id = manager.create(plan["name"], broker, plan, plan["underlyings"], load_settings()["cost_rates"], None, kind="legs")
    return {"id": session_id}


class AlgoRequest(BaseModel):
    algo: str = Field(min_length=1, max_length=20)
    segment: str = Field(min_length=1, max_length=20)
    underlying: str = Field(min_length=1, max_length=40)
    params: Dict[str, Any] = Field(default_factory=dict)
    name: Optional[str] = Field(None, max_length=80)
    broker: Optional[str] = None


@app.get("/api/algos")
def algo_list(segment: str = "NSE_FO") -> List[Dict[str, Any]]:
    """The algo strategies with every editable parameter and its default for this segment."""
    return algos.describe(segment)


@app.post("/api/forward/algo")
def create_algo_test(body: AlgoRequest) -> Dict[str, Any]:
    """Start an algo paper test (scalper, opening range breakout or mother candle) on live prices. No order is sent to the broker."""
    broker = _leg_broker(body.broker)
    _broker_ready(broker)
    plan = algos.build_plan(body.algo, body.segment, body.underlying, body.params, broker, body.name or "")
    session_id = manager.create(plan["name"], broker, plan, plan["underlyings"], load_settings()["cost_rates"], None, kind="algo")
    return {"id": session_id}


class AlgoBacktestRequest(AlgoRequest):
    date_from: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    date_to: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    spread: float = Field(0.3, ge=0, le=20)


@app.post("/api/algos/backtest")
def algo_backtest_run(body: AlgoBacktestRequest) -> Dict[str, Any]:
    """Backtest an algo's settings on Upstox one-minute history (read-only market data, cached after the first run)."""
    broker = _leg_broker(body.broker)
    if broker != "upstox":
        raise HTTPException(422, "Algo backtests use Upstox history, including expired weekly options. Select Upstox in Settings to run one.")
    _broker_ready(broker)
    if body.date_from > body.date_to:
        raise HTTPException(422, "From date must not be after the to date")
    if (date.fromisoformat(body.date_to) - date.fromisoformat(body.date_from)).days > 120:
        raise HTTPException(422, "Backtest at most 120 days at a time")
    params = algos.validate(body.algo, body.params, body.segment)
    history = algo_backtest.History(create_broker("upstox", secure_store.credentials("upstox")), "upstox", body.segment, body.underlying)
    return algo_backtest.run(body.algo, params, history, body.date_from, body.date_to, spread=body.spread)


@app.post("/api/forward/{session_id}/squareoff")
def forward_square_off(session_id: int) -> Dict[str, Any]:
    """Sell a running algo test's open position at the bid now. The test keeps running for its next trade."""
    if session_id not in manager._sessions:
        raise HTTPException(404, "No running algo test with this id")
    if not manager.square_off_session(session_id):
        raise HTTPException(409, "There is no open position to square off")
    return {"squared_off": True}


@app.post("/api/forward/{session_id}/legs/{leg_id}/squareoff")
def forward_square_off_leg(session_id: int, leg_id: str) -> Dict[str, Any]:
    """Close one open leg of a running paper test at its bid (bought leg) or ask (sold leg). The test keeps running."""
    if not re.fullmatch(r"\d+-\d+", leg_id):
        raise HTTPException(422, "A leg id looks like 3-0: the position number and the leg number")
    try:
        return manager.square_off_leg(session_id, leg_id)
    except KeyError:
        raise HTTPException(404, "No running test with this id") from None
    except LookupError:
        raise HTTPException(409, "This leg is not open any more") from None


class LegLevels(BaseModel):
    stop: Optional[float] = None
    target: Optional[float] = None


@app.put("/api/forward/{session_id}/legs/{leg_id}/levels")
def forward_leg_levels(session_id: int, leg_id: str, body: LegLevels) -> Dict[str, Any]:
    """Set or clear (null) the stop and target price typed by hand for one open leg of a running paper test."""
    if not re.fullmatch(r"\d+-\d+", leg_id):
        raise HTTPException(422, "A leg id looks like 3-0: the position number and the leg number")
    try:
        return manager.set_leg_levels(session_id, leg_id, body.stop, body.target)
    except KeyError:
        raise HTTPException(404, "No running test with this id") from None
    except LookupError:
        raise HTTPException(409, "This leg is not open any more") from None
    except ValueError as error:
        raise HTTPException(422, str(error)) from None


class AlgoParamsUpdate(BaseModel):
    params: Dict[str, Any] = Field(min_length=1)


@app.put("/api/forward/{session_id}/params")
def forward_params(session_id: int, body: AlgoParamsUpdate) -> Dict[str, Any]:
    """Change exit and risk settings (profit booking, loss cap, daily loss ...) of a running algo test."""
    params = manager.update_algo_params(session_id, body.params)
    if params is None:
        raise HTTPException(404, "No running algo test with this id")
    return {"params": params}


@app.post("/api/forward/{session_id}/halt")
def forward_halt(session_id: int) -> Dict[str, Any]:
    """Kill switch of a running algo test: close its paper position and take no more entries today."""
    if not manager.halt_session(session_id):
        raise HTTPException(404, "No running algo test with this id")
    return {"halted": True}


@app.delete("/api/forward/{session_id}")
def forward_delete(session_id: int) -> Dict[str, Any]:
    if not manager.delete_session(session_id):
        raise HTTPException(404, "Forward test was not found")
    return {"deleted": True}


@app.get("/api/forward")
def forward_sessions() -> List[Dict[str, Any]]:
    return paper.list_sessions(manager)


@app.get("/api/forward/{session_id}")
def forward_session(session_id: int) -> Dict[str, Any]:
    session = paper.get_session(session_id, manager)
    if session is None:
        raise HTTPException(404, "Forward test was not found")
    if session.get("kind") == "algo":
        session["chain"] = manager.algo_live(session_id)
    return session


@app.get("/api/forward/{session_id}/report.xlsx")
def forward_report(session_id: int) -> Response:
    result = paper.session_report(session_id, "xlsx", manager)
    if result is None:
        raise HTTPException(404, "Forward test was not found")
    name, content = result
    return _excel(content, f"{name}_forward_{session_id}")


@app.get("/api/forward/{session_id}/report.html")
def forward_report_html(session_id: int) -> Response:
    """A running or finished paper test as one HTML page: charts, day-wise P&L, every trade and the open positions."""
    result = paper.session_report(session_id, "html", manager)
    if result is None:
        raise HTTPException(404, "Forward test was not found")
    name, content = result
    return _html(content, f"{name}_forward_{session_id}")


@app.websocket("/api/forward/{session_id}/live")
async def forward_live(websocket: WebSocket, session_id: int) -> None:
    """Pushes LTP and P&L to the page as ticks arrive."""
    if access_problem(websocket.headers, websocket.client.host if websocket.client else "", websocket.cookies, websocket.url.path):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    last, version = None, -1
    closed = asyncio.create_task(websocket.receive_text())      # finishes when the page goes away
    try:
        while not closed.done():
            # wake on every tick (or every second while the market is quiet) and push only what changed
            version = await asyncio.to_thread(manager.wait_change, version, 1.0)
            snapshot = await asyncio.to_thread(manager.live_snapshot, session_id) or {"running": False}
            if snapshot.get("running", True) is not False:
                snapshot = {**snapshot, **await asyncio.to_thread(manager.live_quotes, session_id)}
            if snapshot != last:
                await websocket.send_json(snapshot)
                last = snapshot
    except (WebSocketDisconnect, RuntimeError):
        return
    finally:
        closed.cancel()


@app.post("/api/forward/{session_id}/stop")
def forward_stop(session_id: int) -> Dict[str, Any]:
    if not manager.stop_session(session_id):
        raise HTTPException(404, "Forward test was not found")
    return {"stopped": True}


class AccessRequest(BaseModel):
    key: str = Field(max_length=200)


@app.get("/login")
def login() -> FileResponse:
    return FileResponse(WEB_DIR / "login.html")


@app.post("/api/access")
def grant_access(body: AccessRequest, request: Request) -> JSONResponse:
    client_ip = request.client.host if request.client else ""
    if network.is_locked(client_ip):
        raise HTTPException(429, "Too many wrong attempts. Wait one minute and try again.")
    if not network.key_is_valid(body.key):
        network.record_failure(client_ip)
        raise HTTPException(401, "That access key is not correct.")
    network.clear_failures(client_ip)
    response = JSONResponse({"ok": True})
    response.set_cookie(network.COOKIE, network.cookie_value(), max_age=network.COOKIE_DAYS * 86400, httponly=True, samesite="strict")
    return response


@app.get("/api/network")
def network_info(request: Request) -> Dict[str, Any]:
    port = request.url.port or int(os.environ.get("QT_PORT", "8010"))
    info: Dict[str, Any] = {"url": f"http://{network.primary_ip()}:{port}"}
    if request.client and network.is_this_computer(request.client.host):
        info["access_key"] = network.access_key()
    return info


@app.get("/")
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


def main() -> None:
    port = int(os.environ.get("QT_PORT", "8010"))
    url = f"http://{network.primary_ip()}:{port}"
    print(f"\nQuant Terminal is running at {url}\nAccess key for other devices: {network.access_key()}\nKeep this window open. Press Ctrl+C to stop.\n")
    if not os.environ.get("QT_NO_BROWSER"):
        threading.Timer(1.5, webbrowser.open, [url]).start()
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning")


if __name__ == "__main__":
    main()

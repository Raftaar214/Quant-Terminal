"""Angel One SmartAPI market data."""
from __future__ import annotations

import json
import time
import uuid
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple

import httpx
import numpy as np
import pyotp

from ..config import cache_dir, instruments
from .base import IST, AuthError, Broker, BrokerError, Chain, Instruments, clean_price, parse_candles
from .feeds import AngelFeed

CANDLES = "/rest/secure/angelbroking/historical/v1/getCandleData"

FEED_EXCHANGE = {"NSE": 1, "NFO": 2, "BSE": 3, "BFO": 4, "MCX": 5, "CDS": 13}
FUTURE_TYPES = {"FUTCOM", "FUTIDX"}
BASE_URL = "https://apiconnect.angelone.in"
SCRIP_MASTER_URL = "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json"
LOGIN = "/rest/auth/angelbroking/user/v1/loginByPassword"
PROFILE = "/rest/secure/angelbroking/user/v1/getProfile"
QUOTE = "/rest/secure/angelbroking/market/v1/quote"
TOKENS_PER_REQUEST = 50
STRIKES_EACH_SIDE = 30
AUTH_CODES = {"AG8001", "AG8002", "AG8003", "AB1010", "AB8050", "AB8051", "AB1007"}


class AngelOneBroker(Broker):
    label = "Angel One"

    def __init__(self, credentials: dict, transport=None):
        creds = credentials or {}
        missing = [k for k in ("api_key", "client_id", "pin", "totp_secret") if not creds.get(k)]
        if missing:
            raise AuthError("Angel One settings are incomplete")
        self._creds = creds
        self._jwt: Optional[str] = None
        self._contracts: Dict[Tuple[str, str], Dict[float, Dict[str, str]]] = {}
        self._futures: Dict[str, List[Tuple[str, str]]] = {}
        self._master_day: Optional[str] = None
        mac = ":".join(f"{(uuid.getnode() >> s) & 0xff:02x}" for s in range(40, -8, -8))
        self._client = httpx.Client(base_url=BASE_URL, timeout=15.0, transport=transport, headers={
            "Content-Type": "application/json", "Accept": "application/json", "X-UserType": "USER", "X-SourceID": "WEB",
            "X-ClientLocalIP": "127.0.0.1", "X-ClientPublicIP": "127.0.0.1", "X-MACAddress": mac, "X-PrivateKey": creds["api_key"]})

    def _parse(self, response: httpx.Response):
        if response.status_code in (401, 403):
            raise AuthError("Angel One rejected the saved login details")
        try:
            body = response.json()
        except ValueError:
            raise BrokerError(f"Angel One returned an unreadable response (HTTP {response.status_code})") from None
        if not body.get("status", False):
            code, message = str(body.get("errorcode") or body.get("errorCode") or ""), body.get("message") or "request failed"
            if code in AUTH_CODES or "token" in str(message).lower():
                raise AuthError(f"Angel One login failed: {message}")
            raise BrokerError(f"Angel One error: {message}")
        return body.get("data")

    def _login(self) -> None:
        try:
            code = pyotp.TOTP(self._creds["totp_secret"].replace(" ", "")).now()
        except Exception:
            raise AuthError("The saved TOTP secret is not valid") from None
        body = {"clientcode": self._creds["client_id"], "password": self._creds["pin"], "totp": code}
        try:
            data = self._parse(self._client.post(LOGIN, json=body))
        except httpx.HTTPError as exc:
            raise BrokerError(f"Angel One could not be reached: {type(exc).__name__}") from None
        if not data or not data.get("jwtToken"):
            raise AuthError("Angel One did not return a session")
        token = str(data["jwtToken"])
        self._jwt = token if token.lower().startswith("bearer ") else f"Bearer {token}"
        self._feed_token = str(data.get("feedToken") or "")

    def _request(self, method: str, path: str, payload=None):
        if self._jwt is None:
            self._login()
        for attempt in (1, 2):
            try:
                response = self._client.request(method, path, json=payload, headers={"Authorization": self._jwt})
                return self._parse(response)
            except AuthError:
                if attempt == 2:
                    raise
                self._login()
            except httpx.HTTPError as exc:
                raise BrokerError(f"Angel One could not be reached: {type(exc).__name__}") from None

    def test_connection(self) -> str:
        data = self._request("GET", PROFILE) or {}
        return f"Connected to Angel One as {data.get('clientcode', self._creds['client_id'])}"

    def _load_master(self) -> None:
        today = date.today().isoformat()
        if self._master_day == today:
            return
        path = cache_dir() / f"angel_scrip_master_{today}.json"
        if path.exists():
            records = json.loads(path.read_text(encoding="utf-8"))
        else:
            try:
                response = self._client.get(SCRIP_MASTER_URL, timeout=120.0, headers={"X-PrivateKey": ""})
                response.raise_for_status()
                records = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise BrokerError(f"Angel One instrument list could not be downloaded: {type(exc).__name__}") from None
            wanted = {v["angelone"]["name"] for v in instruments().values()}
            kinds = {v["angelone"].get("option_type", "OPTIDX") for v in instruments().values()} | FUTURE_TYPES
            records = [r for r in records if r.get("instrumenttype") in kinds and r.get("name") in wanted]
            for old in cache_dir().glob("angel_scrip_master_*.json"):
                old.unlink(missing_ok=True)
            path.write_text(json.dumps(records), encoding="utf-8")
        contracts: Dict[Tuple[str, str], Dict[float, Dict[str, str]]] = {}
        futures: Dict[str, List[Tuple[str, str]]] = {}
        names = {v["angelone"]["name"]: k for k, v in instruments().items()}
        for record in records:
            symbol = names.get(record.get("name"))
            if symbol is None:
                continue
            config = instruments()[symbol]["angelone"]
            ticker, kind = str(record.get("symbol", "")), record.get("instrumenttype")
            if record.get("exch_seg") != config["option_exchange"]:
                continue
            try:
                expiry = datetime.strptime(str(record["expiry"]).title(), "%d%b%Y").date().isoformat()
            except (KeyError, ValueError):
                continue
            if kind in FUTURE_TYPES:
                futures.setdefault(symbol, []).append((expiry, str(record["token"])))
                continue
            if kind != config.get("option_type", "OPTIDX") or ticker[-2:] not in ("CE", "PE"):
                continue
            try:
                strike = float(record["strike"]) / 100.0
            except (KeyError, ValueError):
                continue
            contracts.setdefault((symbol, expiry), {}).setdefault(strike, {})[ticker[-2:]] = str(record["token"])
        self._contracts, self._futures, self._master_day = contracts, futures, today

    def _underlying(self, symbol: str, expiry: str) -> Tuple[str, str]:
        """(exchange, token) of the index, or for MCX the future the options are written on."""
        config = instruments()[symbol]["angelone"]
        if config.get("spot_token"):
            return config["spot_exchange"], config["spot_token"]
        later = sorted(f for f in self._futures.get(symbol, []) if f[0] >= expiry)
        if not later:
            raise BrokerError(f"Angel One lists no {symbol} future for options expiring {expiry}")
        return config["option_exchange"], later[0][1]

    def expiries(self, symbol: str) -> List[str]:
        self._load_master()
        return sorted(expiry for name, expiry in self._contracts if name == symbol)

    def _quotes(self, exchange: str, tokens: List[str]) -> Dict[str, float]:
        out: Dict[str, float] = {}
        for start in range(0, len(tokens), TOKENS_PER_REQUEST):
            if start:
                time.sleep(0.25)
            data = self._request("POST", QUOTE, {"mode": "LTP", "exchangeTokens": {exchange: tokens[start:start + TOKENS_PER_REQUEST]}}) or {}
            for row in data.get("fetched") or []:
                out[str(row.get("symbolToken"))] = clean_price(row.get("ltp"))
        return out

    def quotes(self, keys: List[str]) -> Dict[str, Dict[str, Optional[float]]]:
        """Best bid, best ask and LTP for live feed keys ("exchange number|token"), from the FULL market quote."""
        names = {number: name for name, number in FEED_EXCHANGE.items()}
        wanted: Dict[str, Dict[str, str]] = {}
        for key in dict.fromkeys(keys):
            number, _, token = str(key).partition("|")
            if number.isdigit() and int(number) in names and token:
                wanted.setdefault(names[int(number)], {})[token] = key
        out: Dict[str, Dict[str, Optional[float]]] = {}
        for exchange, tokens in wanted.items():
            listed = list(tokens)
            for start in range(0, len(listed), TOKENS_PER_REQUEST):
                if start:
                    time.sleep(0.25)
                data = self._request("POST", QUOTE, {"mode": "FULL", "exchangeTokens": {exchange: listed[start:start + TOKENS_PER_REQUEST]}}) or {}
                for row in data.get("fetched") or []:
                    key = tokens.get(str(row.get("symbolToken")))
                    if key is None:
                        continue
                    depth = row.get("depth") or {}
                    best = lambda side: next((level for level in depth.get(side) or [] if (level.get("price") or 0) > 0), None)
                    bid, ask, ltp = best("buy"), best("sell"), clean_price(row.get("ltp"))
                    out[key] = {"ltp": ltp if np.isfinite(ltp) else None, "bid": float(bid["price"]) if bid else None, "ask": float(ask["price"]) if ask else None,
                                "bid_qty": bid.get("quantity") if bid else None, "ask_qty": ask.get("quantity") if ask else None,
                                "change": row.get("netChange"), "oi": row.get("opnInterest")}
        return out

    def intraday_candles(self, key: str, day: str) -> List[dict]:
        """Today's one-minute candles for a live feed key ("exchange number|token"), read-only historical data."""
        names = {number: name for name, number in FEED_EXCHANGE.items()}
        number, _, token = str(key).partition("|")
        exchange = names.get(int(number)) if number.isdigit() else None
        if not exchange or not token:
            raise BrokerError(f"Angel One cannot read candles for {key}")
        now = datetime.now(IST)
        until = f"{day} 23:59" if day < now.date().isoformat() else now.strftime("%Y-%m-%d %H:%M")
        data = self._request("POST", CANDLES, {"exchange": exchange, "symboltoken": token, "interval": "ONE_MINUTE",
                                               "fromdate": f"{day} 09:00", "todate": until}) or []
        return parse_candles(data, day)

    def chain(self, symbol: str, expiry: str) -> Chain:
        self._load_master()
        listed = self._contracts.get((symbol, expiry))
        if not listed:
            raise BrokerError(f"Angel One lists no contracts for {symbol} {expiry}")
        config = instruments()[symbol]["angelone"]
        spot_exchange, spot_token = self._underlying(symbol, expiry)
        spot = self._quotes(spot_exchange, [spot_token]).get(spot_token, float("nan"))
        if not np.isfinite(spot):
            raise BrokerError(f"Angel One returned no {symbol} underlying price")
        strikes = np.array(sorted(listed))
        centre = int(np.argmin(np.abs(strikes - spot)))
        strikes = strikes[max(centre - STRIKES_EACH_SIDE, 0): centre + STRIKES_EACH_SIDE + 1]
        tokens = [listed[k][side] for k in strikes.tolist() for side in ("CE", "PE") if side in listed[k]]
        prices = self._quotes(config["option_exchange"], tokens)
        quote = lambda strike, side: prices.get(listed[strike].get(side, ""), float("nan"))
        return Chain(symbol, expiry, spot, strikes, np.array([quote(k, "CE") for k in strikes.tolist()]), np.array([quote(k, "PE") for k in strikes.tolist()]))

    def instruments(self, symbol: str, expiry: str) -> Instruments:
        chain = self.chain(symbol, expiry)
        config = instruments()[symbol]["angelone"]
        listed = self._contracts[(symbol, expiry)]
        exchange = FEED_EXCHANGE[config["option_exchange"]]
        contracts = {(float(k), side): f"{exchange}|{listed[float(k)][side]}" for k in chain.strikes.tolist() for side in ("CE", "PE") if side in listed[float(k)]}
        spot_exchange, spot_token = self._underlying(symbol, expiry)
        return Instruments(symbol, expiry, f"{FEED_EXCHANGE[spot_exchange]}|{spot_token}", contracts)

    def _feed_session(self) -> dict:
        self._login()
        if not self._feed_token:
            raise AuthError("Angel One did not return a live feed token")
        return {"jwt": self._jwt, "api_key": self._creds["api_key"], "client_id": self._creds["client_id"], "feed_token": self._feed_token}

    def tick_feed(self, on_ticks, on_status) -> AngelFeed:
        return AngelFeed(self._feed_session, on_ticks, on_status)

    def close(self) -> None:
        self._client.close()

"""Upstox market data (https://upstox.com/developer/api-documentation).

Index options use the option chain API. MCX options are not in that API, so their contracts come
from the Upstox instrument file instead.
"""
from __future__ import annotations

import gzip
import json
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

import httpx
import numpy as np

from ..config import cache_dir, instruments
from .base import AuthError, Broker, BrokerError, Chain, Instruments, clean_price, parse_candles
from .feeds import UpstoxFeed

BASE_URL = "https://api.upstox.com/v2"
INTRADAY_V3 = "https://api.upstox.com/v3/historical-candle/intraday/{key}/minutes/1"
HISTORY_V3 = "https://api.upstox.com/v3/historical-candle/{key}/minutes/1/{to}/{start}"
FEED_AUTHORIZE_URL = "https://api.upstox.com/v3/feed/market-data-feed/authorize"
INSTRUMENT_FILE_URL = "https://assets.upstox.com/market-quote/instruments/exchange/{exchange}.json.gz"
IST = timezone(timedelta(hours=5, minutes=30))


class UpstoxBroker(Broker):
    label = "Upstox"

    def __init__(self, credentials: dict, transport=None):
        token = (credentials or {}).get("access_token")
        if not token:
            raise AuthError("Upstox access token is not saved")
        self._transport = transport
        self._client = httpx.Client(base_url=BASE_URL, timeout=10.0, transport=transport,
                                    headers={"Accept": "application/json", "Authorization": f"Bearer {token}"})
        self._listing: Dict[str, Tuple[str, Dict[str, Dict[str, list]]]] = {}

    def _get(self, path: str, params=None):
        try:
            response = self._client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise BrokerError(f"Upstox could not be reached: {type(exc).__name__}") from None
        if response.status_code in (401, 403):
            raise AuthError("Upstox rejected the access token. It may have expired, please save a new one.")
        try:
            body = response.json()
        except ValueError:
            raise BrokerError(f"Upstox returned an unreadable response (HTTP {response.status_code})") from None
        if response.status_code >= 400 or body.get("status") != "success":
            errors = body.get("errors") or [{}]
            raise BrokerError(f"Upstox error: {errors[0].get('message') or response.status_code}")
        return body.get("data")

    def test_connection(self) -> str:
        """Profile needs a full login token. A read-only Analytics Token is checked on market data instead."""
        try:
            data = self._get("/user/profile") or {}
            return f"Connected to Upstox as {data.get('user_id', 'your account')}"
        except BrokerError:
            pass
        try:
            self._get("/option/contract", {"instrument_key": self._key("NIFTY")})
        except AuthError:
            raise AuthError("Upstox rejected this token for market data. It may have expired or been revoked. Generate a new token and save it again.") from None
        return "Connected to Upstox with a read-only token. Market data and the live feed are available."

    @staticmethod
    def _config(symbol: str) -> dict:
        return instruments()[symbol]["upstox"]

    def _from_file(self, symbol: str) -> bool:
        return "exchange" in self._config(symbol)

    def _key(self, symbol: str) -> str:
        return self._config(symbol)["underlying_key"]

    @staticmethod
    def _underlying(row: dict) -> str:
        return str(row.get("underlying_symbol") or row.get("name") or "").replace(" ", "").upper()

    def _records(self, symbol: str) -> Dict[str, list]:
        """Options as (expiry, strike, CE or PE, key) and futures as (expiry, key) for one MCX underlying."""
        exchange = self._config(symbol)["exchange"]
        today = date.today().isoformat()
        cached = self._listing.get(exchange)
        if cached is None or cached[0] != today:
            path = cache_dir() / f"upstox_{exchange}_{today}.json"
            if path.exists():
                rows = json.loads(path.read_text(encoding="utf-8"))
            else:
                try:
                    with httpx.Client(timeout=60.0, transport=self._transport) as client:
                        response = client.get(INSTRUMENT_FILE_URL.format(exchange=exchange))
                    response.raise_for_status()
                    rows = json.loads(gzip.decompress(response.content))
                except (httpx.HTTPError, ValueError, OSError) as exc:
                    raise BrokerError(f"Upstox instrument list could not be downloaded: {type(exc).__name__}") from None
                wanted = {v["upstox"]["underlying_symbol"] for v in instruments().values() if v["upstox"].get("exchange") == exchange}
                rows = [r for r in rows if self._underlying(r) in wanted and r.get("instrument_type") in ("CE", "PE", "FUT")]
                for old in cache_dir().glob(f"upstox_{exchange}_*.json"):
                    old.unlink(missing_ok=True)
                path.write_text(json.dumps(rows), encoding="utf-8")
            grouped: Dict[str, Dict[str, list]] = {}
            for row in rows:
                try:
                    expiry = datetime.fromtimestamp(int(row["expiry"]) / 1000, IST).date().isoformat()
                except (KeyError, TypeError, ValueError):
                    continue
                item = grouped.setdefault(self._underlying(row), {"options": [], "futures": []})
                if row["instrument_type"] == "FUT":
                    item["futures"].append((expiry, row["instrument_key"]))
                elif row.get("strike_price") is not None:
                    item["options"].append((expiry, float(row["strike_price"]), row["instrument_type"], row["instrument_key"]))
            cached = (today, grouped)
            self._listing[exchange] = cached
        return cached[1].get(self._config(symbol)["underlying_symbol"], {"options": [], "futures": []})

    def _future_for(self, symbol: str, expiry: str) -> str:
        later = sorted(f for f in self._records(symbol)["futures"] if f[0] >= expiry)
        if not later:
            raise BrokerError(f"Upstox lists no {symbol} future for options expiring {expiry}")
        return later[0][1]

    def expiries(self, symbol: str) -> List[str]:
        if self._from_file(symbol):
            return sorted({item[0] for item in self._records(symbol)["options"]})
        data = self._get("/option/contract", {"instrument_key": self._key(symbol)}) or []
        return sorted({str(item["expiry"])[:10] for item in data if item.get("expiry")})

    def chain(self, symbol: str, expiry: str) -> Chain:
        if self._from_file(symbol):
            raise BrokerError("Upstox has no option chain service for MCX. Live MCX prices come from the tick feed.")
        rows = self._get("/option/chain", {"instrument_key": self._key(symbol), "expiry_date": expiry}) or []
        rows = sorted((r for r in rows if r.get("strike_price") is not None), key=lambda r: float(r["strike_price"]))
        if not rows:
            raise BrokerError(f"Upstox returned no option chain for {symbol} {expiry}")
        ltp = lambda row, side: clean_price(((row.get(side) or {}).get("market_data") or {}).get("ltp"))
        return Chain(symbol, expiry, clean_price(rows[0].get("underlying_spot_price")),
                     np.array([float(r["strike_price"]) for r in rows]),
                     np.array([ltp(r, "call_options") for r in rows]), np.array([ltp(r, "put_options") for r in rows]))

    def instruments(self, symbol: str, expiry: str) -> Instruments:
        if self._from_file(symbol):
            contracts = {(strike, kind): key for when, strike, kind, key in self._records(symbol)["options"] if when == expiry}
            if not contracts:
                raise BrokerError(f"Upstox lists no {symbol} options for {expiry}")
            return Instruments(symbol, expiry, self._future_for(symbol, expiry), contracts)
        rows = self._get("/option/chain", {"instrument_key": self._key(symbol), "expiry_date": expiry}) or []
        contracts = {}
        for row in rows:
            for kind, side in (("CE", "call_options"), ("PE", "put_options")):
                key = (row.get(side) or {}).get("instrument_key")
                if key and row.get("strike_price") is not None:
                    contracts[(float(row["strike_price"]), kind)] = key
        if not contracts:
            raise BrokerError(f"Upstox returned no contracts for {symbol} {expiry}")
        return Instruments(symbol, expiry, self._key(symbol), contracts)

    def quotes(self, keys: List[str]) -> Dict[str, Dict[str, Optional[float]]]:
        """Full market quotes: last price and the top of the order book (read-only market data)."""
        keys = list(dict.fromkeys(k for k in keys if k))
        out: Dict[str, Dict[str, Optional[float]]] = {}
        for start in range(0, len(keys), 500):
            data = self._get("/market-quote/quotes", {"instrument_key": ",".join(keys[start:start + 500])}) or {}
            for item in data.values():
                key = item.get("instrument_token")
                if not key:
                    continue
                depth = item.get("depth") or {}
                best = lambda side: next((level for level in depth.get(side) or [] if (level.get("price") or 0) > 0), None)
                bid, ask = best("buy"), best("sell")
                ltp = item.get("last_price")
                out[key] = {"ltp": float(ltp) if ltp else None, "bid": float(bid["price"]) if bid else None, "ask": float(ask["price"]) if ask else None,
                            "bid_qty": bid.get("quantity") if bid else None, "ask_qty": ask.get("quantity") if ask else None,
                            "change": item.get("net_change"), "oi": item.get("oi")}
        return out

    def intraday_candles(self, key: str, day: str) -> List[dict]:
        """Today's one-minute candles (read-only market data). The v3 intraday API first, the v2 one if v3 refuses."""
        path_key = quote(key, safe="")
        try:
            data = self._get(INTRADAY_V3.format(key=path_key))
        except AuthError:
            raise
        except BrokerError:
            data = self._get(f"/historical-candle/intraday/{path_key}/1minute")
        return parse_candles((data or {}).get("candles") or [], day)

    # ---- read-only history for backtests: active contracts (v3) and expired weekly contracts
    def historical_candles(self, key: str, start: str, end: str) -> list:
        """One-minute candle rows [timestamp, o, h, l, c, volume, oi] of an active instrument, start to end (YYYY-MM-DD)."""
        data = self._get(HISTORY_V3.format(key=quote(key, safe=""), to=end, start=start))
        return (data or {}).get("candles") or []

    def expired_expiries(self, underlying_key: str) -> List[str]:
        return sorted(str(x)[:10] for x in (self._get("/expired-instruments/expiries", {"instrument_key": underlying_key}) or []))

    def expired_contracts(self, kind: str, underlying_key: str, expiry: str) -> list:
        """kind "option" or "future": the contracts of an underlying that expired on `expiry`."""
        return self._get(f"/expired-instruments/{kind}/contract", {"instrument_key": underlying_key, "expiry_date": expiry}) or []

    def expired_candles(self, key: str, start: str, end: str) -> list:
        data = self._get(f"/expired-instruments/historical-candle/{quote(key, safe='')}/1minute/{end}/{start}")
        return (data or {}).get("candles") or []

    def _authorize(self) -> str:
        data = self._get(FEED_AUTHORIZE_URL) or {}
        uri = data.get("authorized_redirect_uri") or data.get("authorizedRedirectUri")
        if not uri:
            raise BrokerError("Upstox did not return a live feed address")
        return uri

    def tick_feed(self, on_ticks, on_status) -> UpstoxFeed:
        return UpstoxFeed(self._authorize, on_ticks, on_status)

    def close(self) -> None:
        self._client.close()

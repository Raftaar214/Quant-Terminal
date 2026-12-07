"""Read-only Upstox market data for the option alarm: the NIFTY option contract list, the index price, the candle of the
minute that just ended, the minute now forming (live) and today's one-minute history (to fill minutes missed). Never places or changes an order."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote

API = "https://api.upstox.com"
INDEX_KEY = "NSE_INDEX|Nifty 50"
IST = timezone(timedelta(hours=5, minutes=30))


class TokenError(Exception):
    """The token is missing, expired or refused."""


class FeedError(Exception):
    """Upstox could not be reached or gave an unusable answer."""


def _query(params: Dict[str, str]) -> str:
    return "&".join(f"{k}={quote(str(v), safe=',')}" for k, v in params.items())


def _urlopen(request, timeout):
    return urllib.request.urlopen(request, timeout=timeout)


class Upstox:
    def __init__(self, token: str, opener: Callable = _urlopen, timeout: float = 10.0):
        token = (token or "").strip()
        if not token:
            raise TokenError("No Upstox token saved")
        # Upstox's firewall (Cloudflare 1010) blocks Python's default User-Agent, so name the program
        self._headers = {"Accept": "application/json", "Authorization": f"Bearer {token}", "User-Agent": "NiftyOptionAlarm/1.0"}
        self._open = opener
        self._timeout = timeout

    def _get(self, path: str, params: Optional[Dict[str, str]] = None):
        url = API + path + ("?" + _query(params) if params else "")
        request = urllib.request.Request(url, headers=self._headers)
        try:
            with self._open(request, self._timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                text = exc.read(400).decode("utf-8", "replace").lower()
            except (OSError, AttributeError):
                text = ""
            if "cloudflare" in text:
                raise FeedError("Upstox's firewall blocked the request (Cloudflare). Check the internet or proxy on this PC") from None
            if exc.code in (401, 403):
                raise TokenError("Upstox refused the token (it may have expired)") from None
            raise FeedError(f"Upstox answered HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise FeedError(f"Upstox could not be reached ({type(exc).__name__})") from None
        except ValueError:
            raise FeedError("Upstox gave an unreadable answer") from None
        if body.get("status") != "success":
            errors = body.get("errors") or [{}]
            raise FeedError(f"Upstox error: {errors[0].get('message') or 'unknown'}")
        return body.get("data")

    def contracts(self) -> List[dict]:
        """Every NIFTY option contract that is trading: dicts with expiry (YYYY-MM-DD), strike_price, instrument_type, instrument_key."""
        return self._get("/v2/option/contract", {"instrument_key": INDEX_KEY}) or []

    def spot(self) -> float:
        data = self._get("/v2/market-quote/ltp", {"instrument_key": INDEX_KEY}) or {}
        for item in data.values():
            if item.get("last_price"):
                return float(item["last_price"])
        raise FeedError("Upstox gave no NIFTY price")

    def minute_closes(self, keys: Iterable[str], minute_start: datetime) -> Dict[str, float]:
        """Close of the one-minute candle starting at minute_start, for every key that traded in that minute."""
        keys = list(dict.fromkeys(keys))
        want = int(minute_start.timestamp() * 1000)
        out: Dict[str, float] = {}
        for start in range(0, len(keys), 400):
            data = self._get("/v3/market-quote/ohlc", {"instrument_key": ",".join(keys[start:start + 400]), "interval": "I1"}) or {}
            for item in data.values():
                key, prev = item.get("instrument_token"), item.get("prev_ohlc") or {}
                if not key or prev.get("ts") != want or prev.get("close") is None:
                    continue
                if "volume" in prev and not prev["volume"] and not key.startswith("NSE_INDEX"):
                    continue
                out[key] = float(prev["close"])
        return out

    def forming_prices(self, keys: Iterable[str], minute_start: datetime) -> Dict[str, float]:
        """Latest price inside the one-minute candle now forming (it started at minute_start), for every key Upstox has
        a candle for. At the end of the minute this is that minute's close."""
        keys = list(dict.fromkeys(keys))
        want = int(minute_start.timestamp() * 1000)
        out: Dict[str, float] = {}
        for start in range(0, len(keys), 400):
            data = self._get("/v3/market-quote/ohlc", {"instrument_key": ",".join(keys[start:start + 400]), "interval": "I1"}) or {}
            for item in data.values():
                key, live = item.get("instrument_token"), item.get("live_ohlc") or {}
                if key and live.get("ts") == want and live.get("close") is not None:
                    out[key] = float(live["close"])
        return out

    def intraday(self, key: str) -> Dict[int, Tuple[float, float, float]]:
        """Today's one-minute candles of one instrument: {minute after midnight: (high, low, close)}."""
        data = self._get(f"/v3/historical-candle/intraday/{quote(key, safe='')}/minutes/1") or {}
        out: Dict[int, Tuple[float, float, float]] = {}
        for row in data.get("candles") or []:
            try:
                stamp = datetime.fromisoformat(str(row[0])).astimezone(IST)
                out[stamp.hour * 60 + stamp.minute] = (float(row[2]), float(row[3]), float(row[4]))
            except (TypeError, ValueError, IndexError):
                continue
        return out

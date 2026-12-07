"""Live tick feeds. These connections only receive prices; nothing here can place an order."""
from __future__ import annotations

import json
import struct
import threading
import time
import uuid
from typing import Callable, Iterable, List, Optional, Set, Tuple

import websocket

# A tick is (key, last price, best bid, best ask, extra). Bid and ask are None when not sent. extra holds what else the
# feed sent: volume traded today ("volume"), open interest ("oi") and the quantity at the best bid and ask ("bid_qty",
# "ask_qty") and the exchange time of the last trade in epoch milliseconds ("ltt"). Volume and open interest are in the
# feed's own units (quantity for Upstox and Angel One F&O).
Tick = Tuple
ANGEL_URL = "wss://smartapisocket.angelone.in/smart-stream"
ANGEL_PACKET = struct.Struct("<BB25sqqq")
ANGEL_LEVEL = struct.Struct("<hqqh")          # SnapQuote best-five entry: buy (1) or sell (0), quantity, price, orders
ANGEL_DEPTH_AT, ANGEL_SNAP_SIZE = 147, 347
ANGEL_VOLUME_AT, ANGEL_OI_AT = 67, 131        # volume traded today and open interest, int64, in Quote and SnapQuote
ANGEL_DIVISOR = {13: 1e7}                     # currency prices come in units of 1e-7 rupee; every other segment in paise
UPSTOX_FULL_LIMIT = 1500
PLAUSIBLE_MS = 10 ** 12                       # a trade time in epoch milliseconds is after 2001; smaller values are not times                      # Upstox allows up to 2000 instruments in full mode on one connection


def _varint(data: bytes, at: int) -> Tuple[int, int]:
    value = shift = 0
    while True:
        byte = data[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, at
        shift += 7


def _fields(data: bytes):
    """Yield (field number, value) from a protobuf message."""
    at, end = 0, len(data)
    while at < end:
        key, at = _varint(data, at)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, at = _varint(data, at)
        elif wire == 1:
            value, at = data[at:at + 8], at + 8
        elif wire == 2:
            size, at = _varint(data, at)
            value, at = data[at:at + size], at + size
        elif wire == 5:
            value, at = data[at:at + 4], at + 4
        else:
            raise ValueError("Unsupported protobuf field")
        yield number, value


def _ltp(ltpc: bytes) -> Optional[float]:
    for number, value in _fields(ltpc):
        if number == 1 and isinstance(value, bytes) and len(value) == 8:
            return struct.unpack("<d", value)[0]
    return None


def _ltpc(ltpc: bytes) -> Tuple[Optional[float], Optional[int]]:
    """(last price, last trade time in epoch milliseconds) of an LTPC message: ltp=1, ltt=2."""
    price = stamp = None
    for number, value in _fields(ltpc):
        if number == 1 and isinstance(value, bytes) and len(value) == 8:
            price = struct.unpack("<d", value)[0]
        elif number == 2 and isinstance(value, int):
            stamp = value
    return price, stamp


def _quote_full(quote: bytes) -> Tuple[Optional[float], Optional[float], Optional[int], Optional[int]]:
    """Best bid, ask and their quantities from a Quote. The prices are its two double fields, bid first, in both feed
    versions. v3 is bidQ=1, bidP=2, askQ=3, askP=4; v2 is bq=1, bp=2, bno=3, aq=4, ap=5."""
    prices, counts, doubles = [], {}, set()
    for number, value in _fields(quote):
        if isinstance(value, bytes) and len(value) == 8:
            prices.append(struct.unpack("<d", value)[0])
            doubles.add(number)
        elif isinstance(value, int):
            counts[number] = value
    clean = lambda v: v if v is not None and v > 0 else None
    bid, ask = (clean(prices[0]) if prices else None), (clean(prices[1]) if len(prices) > 1 else None)
    bid_qty = counts.get(1)
    ask_qty = counts.get(3) if 4 in doubles else counts.get(4)
    return bid, ask, (bid_qty if bid else None), (ask_qty if ask else None)


def _quote(quote: bytes) -> Tuple[Optional[float], Optional[float]]:
    return _quote_full(quote)[:2]


def _double(value) -> Optional[float]:
    return struct.unpack("<d", value)[0] if isinstance(value, bytes) and len(value) == 8 else None


def _feed_all(feed: bytes) -> Tuple[Optional[float], Optional[float], Optional[float], dict]:
    """(last price, best bid, best ask, extra) of one Feed message."""
    ltp = bid = ask = traded = None
    extra: dict = {}

    def depth(quote: bytes) -> None:
        nonlocal bid, ask
        bid, ask, bid_qty, ask_qty = _quote_full(quote)
        if bid_qty is not None:
            extra["bid_qty"] = bid_qty
        if ask_qty is not None:
            extra["ask_qty"] = ask_qty

    for number, value in _fields(feed):
        if number == 1:                                  # ltpc only
            ltp, traded = _ltpc(value)
        elif number == 2:                                # fullFeed: marketFF (ltpc, marketLevel, greeks, ohlc, atp, vtt, oi, ...) or indexFF
            for kind, inner in _fields(value):
                for field, item in _fields(inner):
                    if field == 1:
                        ltp, traded = _ltpc(item)
                    elif field == 2 and kind == 1:       # marketLevel: repeated Quote, best level first
                        for level, quote in _fields(item):
                            if level == 1:
                                depth(quote)
                                break
                    elif field == 6 and kind == 1 and isinstance(item, int):
                        extra["volume"] = float(item)
                    elif field == 7 and kind == 1 and _double(item) is not None:
                        extra["oi"] = _double(item)
        elif number == 3:                                # firstLevelWithGreeks: ltpc, firstDepth, greeks, vtt, oi, iv
            for field, item in _fields(value):
                if field == 1:
                    ltp, traded = _ltpc(item)
                elif field == 2:
                    depth(item)
                elif field == 4 and isinstance(item, int):
                    extra["volume"] = float(item)
                elif field == 5 and _double(item) is not None:
                    extra["oi"] = _double(item)
    if traded and traded > PLAUSIBLE_MS:
        extra["ltt"] = traded                            # exchange time of the last trade: one-minute candles are built by it
    return ltp, bid, ask, extra


def _feed_values(feed: bytes) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    """(last price, best bid, best ask) of one Feed message."""
    return _feed_all(feed)[:3]


def _feed_price(feed: bytes) -> Optional[float]:
    return _feed_values(feed)[0]


def decode_upstox(frame: bytes) -> List[Tick]:
    ticks: List[Tick] = []
    for number, entry in _fields(frame):
        if number != 2:
            continue
        key, values = None, (None, None, None, {})
        for field, value in _fields(entry):
            if field == 1:
                key = value.decode("utf-8")
            elif field == 2:
                values = _feed_all(value)
        price, bid, ask, extra = values
        if key and price is not None and price > 0:
            ticks.append((key, price, bid, ask, extra))
    return ticks


def decode_angel(frame: bytes) -> List[Tick]:
    if len(frame) < ANGEL_PACKET.size:
        return []
    mode, exchange, token, _, traded, price = ANGEL_PACKET.unpack_from(frame)
    if mode not in (1, 2, 3) or price <= 0:
        return []
    name = token.split(b"\x00", 1)[0].decode("ascii")
    divisor = ANGEL_DIVISOR.get(exchange, 100.0)
    bid = ask = None
    extra: dict = {}
    if traded > PLAUSIBLE_MS:
        extra["ltt"] = traded                                # exchange time of the tick, epoch milliseconds
    if mode in (2, 3) and len(frame) >= ANGEL_VOLUME_AT + 8:  # Quote and SnapQuote: volume traded today
        extra["volume"] = float(struct.unpack_from("<q", frame, ANGEL_VOLUME_AT)[0])
    if mode == 3 and len(frame) >= ANGEL_SNAP_SIZE:          # SnapQuote carries open interest and the best five buy and sell levels
        extra["oi"] = float(struct.unpack_from("<q", frame, ANGEL_OI_AT)[0])
        for number in range(10):
            side, qty, level, _ = ANGEL_LEVEL.unpack_from(frame, ANGEL_DEPTH_AT + number * ANGEL_LEVEL.size)
            if level <= 0:
                continue
            if side == 1 and bid is None:
                bid, extra["bid_qty"] = level / divisor, int(qty)
            elif side == 0 and ask is None:
                ask, extra["ask_qty"] = level / divisor, int(qty)
    return [(f"{exchange}|{name}", price / divisor, bid, ask, extra)]


class TickFeed:
    """Keeps one websocket connected, reconnecting after any interruption."""

    heartbeat_seconds: Optional[float] = None

    def __init__(self, on_ticks: Callable[[List[Tick]], None], on_status: Callable[[str], None]):
        self.on_ticks, self.on_status = on_ticks, on_status
        self.keys: Set[str] = set()
        self._sent: Set[str] = set()
        self._full: Set[str] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def open_socket(self):
        raise NotImplementedError

    def send_subscribe(self, socket, keys: List[str]) -> None:
        raise NotImplementedError

    def send_unsubscribe(self, socket, keys: List[str]) -> None:
        raise NotImplementedError

    def decode(self, frame: bytes) -> List[Tick]:
        raise NotImplementedError

    def subscribe(self, keys: Iterable[str]) -> None:
        with self._lock:
            self.keys |= set(keys)

    def set_keys(self, keys: Iterable[str]) -> None:
        """The exact instruments to stream. New ones are subscribed and dropped ones unsubscribed on the open connection."""
        with self._lock:
            self.keys = set(keys)

    def _sync(self, socket) -> None:
        """Bring the connection's subscriptions in line with the wanted keys."""
        with self._lock:
            fresh = sorted(self.keys - self._sent)
            stale = sorted(self._sent - self.keys)
            self._sent = (self._sent | set(fresh)) - set(stale)
        if stale:
            self.send_unsubscribe(socket, stale)
        if fresh:
            self.send_subscribe(socket, fresh)

    def start(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="tick-feed", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _pump(self, socket) -> None:
        last_beat = time.monotonic()
        while not self._stop.is_set():
            self._sync(socket)
            if self.heartbeat_seconds and time.monotonic() - last_beat >= self.heartbeat_seconds:
                socket.send("ping")
                last_beat = time.monotonic()
            try:
                frame = socket.recv()
            except websocket.WebSocketTimeoutException:
                continue
            if isinstance(frame, bytes) and frame:
                ticks = self.decode(frame)
                if ticks:
                    self.on_ticks(ticks)
            elif frame in ("", b""):
                raise ConnectionError("Feed closed")

    def _run(self) -> None:
        delay = 1.0
        while not self._stop.is_set():
            socket = None
            try:
                socket = self.open_socket()
                socket.settimeout(1.0)
                with self._lock:
                    self._sent = set()
                    self._full = set()
                self.on_status("connected")
                delay = 1.0
                self._pump(socket)
            except Exception as exc:  # any network fault must lead to a reconnect, never a crash
                self.on_status(f"reconnecting: {type(exc).__name__}")
            finally:
                if socket is not None:
                    try:
                        socket.close()
                    except Exception:
                        pass
            self._stop.wait(delay)
            delay = min(delay * 2, 30.0)


class UpstoxFeed(TickFeed):
    def __init__(self, authorize: Callable[[], str], on_ticks, on_status):
        super().__init__(on_ticks, on_status)
        self.authorize = authorize

    def open_socket(self):
        return websocket.create_connection(self.authorize(), timeout=10)

    def send_subscribe(self, socket, keys: List[str]) -> None:
        """Indices stream last price only. Other instruments stream in full mode, which adds the order book's best levels."""
        with self._lock:
            full = self._full
            modes = {"ltpc": [], "full": []}
            for key in keys:
                if "_INDEX|" in key or (key not in full and len(full) >= UPSTOX_FULL_LIMIT):
                    modes["ltpc"].append(key)
                else:
                    full.add(key)
                    modes["full"].append(key)
        for mode, items in modes.items():
            for start in range(0, len(items), 500):
                message = {"guid": uuid.uuid4().hex[:20], "method": "sub", "data": {"mode": mode, "instrumentKeys": items[start:start + 500]}}
                socket.send_binary(json.dumps(message).encode("utf-8"))

    def send_unsubscribe(self, socket, keys: List[str]) -> None:
        with self._lock:
            self._full -= set(keys)
        for start in range(0, len(keys), 500):
            message = {"guid": uuid.uuid4().hex[:20], "method": "unsub", "data": {"instrumentKeys": keys[start:start + 500]}}
            socket.send_binary(json.dumps(message).encode("utf-8"))

    def decode(self, frame: bytes) -> List[Tick]:
        return decode_upstox(frame)


class AngelFeed(TickFeed):
    heartbeat_seconds = 10.0

    def __init__(self, session: Callable[[], dict], on_ticks, on_status):
        super().__init__(on_ticks, on_status)
        self.session = session

    def open_socket(self):
        info = self.session()
        headers = [f"Authorization: {info['jwt']}", f"x-api-key: {info['api_key']}", f"x-client-code: {info['client_id']}", f"x-feed-token: {info['feed_token']}"]
        return websocket.create_connection(ANGEL_URL, header=headers, timeout=10)

    @staticmethod
    def _token_list(keys: List[str]) -> list:
        grouped: dict = {}
        for key in keys:
            exchange, token = key.split("|", 1)
            grouped.setdefault(int(exchange), []).append(token)
        return [{"exchangeType": exchange, "tokens": items} for exchange, items in grouped.items()]

    def send_subscribe(self, socket, keys: List[str]) -> None:
        # action 1 subscribes; mode 3 is SnapQuote: last price plus the best five bid and ask levels on every update
        socket.send(json.dumps({"correlationID": uuid.uuid4().hex[:10], "action": 1, "params": {"mode": 3, "tokenList": self._token_list(keys)}}))

    def send_unsubscribe(self, socket, keys: List[str]) -> None:
        # action 0 unsubscribes, in the mode the tokens were subscribed with
        socket.send(json.dumps({"correlationID": uuid.uuid4().hex[:10], "action": 0, "params": {"mode": 3, "tokenList": self._token_list(keys)}}))

    def decode(self, frame: bytes) -> List[Tick]:
        return decode_angel(frame)

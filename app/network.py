"""Network address of this computer and the access key that protects the app on the network."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import socket
import threading
import time
from typing import Dict, List, Set, Tuple
from urllib.parse import urlsplit

from .config import runtime_dir

COOKIE = "qt_access"
COOKIE_DAYS = 30
LOCAL_NAMES = {"localhost", "127.0.0.1", "::1"}
LOOPBACK = {"127.0.0.1", "::1"}
MAX_FAILURES = 5
LOCK_SECONDS = 60.0
_lock = threading.Lock()
_ips: Tuple[float, List[str]] = (0.0, [])
_failures: Dict[str, Tuple[int, float]] = {}


def primary_ip() -> str:
    """The address other devices use to reach this computer. Connecting a UDP socket sends no data."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("10.255.255.255", 1))
            return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def system_ips() -> List[str]:
    global _ips
    now = time.monotonic()
    if now - _ips[0] > 30.0:
        found = {primary_ip()}
        try:
            found |= {item[4][0] for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)}
        except OSError:
            pass
        _ips = (now, sorted(found))
    return _ips[1]


def allowed_hosts() -> Set[str]:
    return LOCAL_NAMES | set(system_ips())


def host_name(header: str) -> str:
    try:
        return (urlsplit(f"//{header}").hostname or "").lower()
    except ValueError:
        return ""


def is_this_computer(client_ip: str) -> bool:
    return client_ip in LOOPBACK or client_ip in system_ips()


def access_key() -> str:
    path = runtime_dir() / "access_key.txt"
    with _lock:
        if not path.exists():
            path.write_text(secrets.token_urlsafe(12), encoding="utf-8")
        return path.read_text(encoding="utf-8").strip()


def cookie_value() -> str:
    return hashlib.sha256(f"quant-terminal:{access_key()}".encode("utf-8")).hexdigest()


def cookie_is_valid(value: str) -> bool:
    return bool(value) and hmac.compare_digest(value, cookie_value())


def key_is_valid(given: str) -> bool:
    return hmac.compare_digest(given.strip().encode("utf-8"), access_key().encode("utf-8"))


def is_locked(client_ip: str) -> bool:
    with _lock:
        count, until = _failures.get(client_ip, (0, 0.0))
        return count >= MAX_FAILURES and time.monotonic() < until


def record_failure(client_ip: str) -> None:
    with _lock:
        count, until = _failures.get(client_ip, (0, 0.0))
        if count >= MAX_FAILURES and time.monotonic() >= until:
            count = 0
        _failures[client_ip] = (count + 1, time.monotonic() + LOCK_SECONDS)


def clear_failures(client_ip: str) -> None:
    with _lock:
        _failures.pop(client_ip, None)

"""Encrypted broker credentials. Values are never logged and never returned to the browser."""
from __future__ import annotations

import base64
import json
import os
import sys
import threading
from typing import Any, Dict, List

from cryptography.fernet import Fernet, InvalidToken

from .config import runtime_dir

BROKERS: Dict[str, Dict[str, Any]] = {
    "upstox": {"label": "Upstox", "fields": [
        {"name": "access_token", "label": "Access token", "secret": True, "required": True},
    ]},
    "angelone": {"label": "Angel One", "fields": [
        {"name": "api_key", "label": "API key", "secret": True, "required": True},
        {"name": "api_secret", "label": "API secret", "secret": True, "required": False},
        {"name": "client_id", "label": "User ID (client code)", "secret": False, "required": True},
        {"name": "pin", "label": "PIN", "secret": True, "required": True},
        {"name": "totp_secret", "label": "TOTP secret", "secret": True, "required": True},
    ]},
}
_lock = threading.Lock()


def _protect(data: bytes) -> bytes:
    if sys.platform != "win32":
        return data
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    source = Blob(len(data), ctypes.cast(ctypes.create_string_buffer(data, len(data)), ctypes.POINTER(ctypes.c_char)))
    target = Blob()
    if not ctypes.windll.crypt32.CryptProtectData(ctypes.byref(source), None, None, None, None, 0, ctypes.byref(target)):
        raise OSError("Windows could not protect the encryption key")
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(target.pbData)


def _unprotect(data: bytes) -> bytes:
    if sys.platform != "win32":
        return data
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    source = Blob(len(data), ctypes.cast(ctypes.create_string_buffer(data, len(data)), ctypes.POINTER(ctypes.c_char)))
    target = Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 0, ctypes.byref(target)):
        raise OSError("Windows could not unlock the encryption key")
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(target.pbData)


def _cipher() -> Fernet:
    path = runtime_dir() / "secret.key"
    if path.exists():
        return Fernet(_unprotect(base64.b64decode(path.read_bytes())))
    key = Fernet.generate_key()
    path.write_bytes(base64.b64encode(_protect(key)))
    if sys.platform != "win32":
        os.chmod(path, 0o600)
    return Fernet(key)


def _vault() -> Dict[str, Dict[str, str]]:
    path = runtime_dir() / "brokers.enc"
    if not path.exists():
        return {}
    try:
        return json.loads(_cipher().decrypt(path.read_bytes()))
    except (InvalidToken, OSError, ValueError) as exc:
        raise ValueError("Saved broker settings could not be unlocked. Please enter them again.") from exc


def _write(vault: Dict[str, Dict[str, str]]) -> None:
    path = runtime_dir() / "brokers.enc"
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(_cipher().encrypt(json.dumps(vault).encode("utf-8")))
    os.replace(tmp, path)


def _definition(broker: str) -> Dict[str, Any]:
    if broker not in BROKERS:
        raise ValueError("Unknown broker")
    return BROKERS[broker]


def save(broker: str, values: Dict[str, Any]) -> Dict[str, Any]:
    """Store non-blank values. A blank field keeps what is already saved."""
    fields = {f["name"]: f for f in _definition(broker)["fields"]}
    unknown = set(values) - set(fields)
    if unknown:
        raise ValueError(f"Unknown field: {sorted(unknown)[0]}")
    with _lock:
        vault = _vault()
        current = dict(vault.get(broker, {}))
        for name, value in values.items():
            text = "" if value is None else str(value).strip()
            if text:
                current[name] = text
        missing = [f["label"] for f in fields.values() if f["required"] and not current.get(f["name"])]
        if missing:
            raise ValueError(f"Please enter: {', '.join(missing)}")
        vault[broker] = current
        _write(vault)
    return describe(broker)


def clear(broker: str) -> None:
    _definition(broker)
    with _lock:
        vault = _vault()
        vault.pop(broker, None)
        _write(vault)


def credentials(broker: str) -> Dict[str, str]:
    _definition(broker)
    return dict(_vault().get(broker, {}))


def _mask(field: Dict[str, Any], value: str) -> str:
    if not value:
        return ""
    if not field["secret"]:
        return value
    return "Saved"


def describe(broker: str) -> Dict[str, Any]:
    definition = _definition(broker)
    saved = credentials(broker)
    fields: List[Dict[str, Any]] = []
    for field in definition["fields"]:
        fields.append({**field, "saved": bool(saved.get(field["name"])), "display": _mask(field, saved.get(field["name"], ""))})
    configured = all(saved.get(f["name"]) for f in definition["fields"] if f["required"])
    return {"id": broker, "label": definition["label"], "configured": configured, "fields": fields}


def describe_all() -> List[Dict[str, Any]]:
    return [describe(broker) for broker in BROKERS]

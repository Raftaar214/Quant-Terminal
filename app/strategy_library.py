"""Strategies from strategies/json and strategies/py."""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .config import strategies_dir
from .strategy_spec import SpecError, parse_strategy, unwrap


def _summary(identifier: str, source: str, document: Dict[str, Any]) -> Dict[str, Any]:
    item = {"id": identifier, "source": source, "name": str(unwrap(document).get("name") or identifier), "supported": True, "problem": None}
    try:
        spec = parse_strategy(document)
        item["symbols"] = [s.symbol for s in spec.symbols]
    except SpecError as exc:
        item.update(supported=False, problem=str(exc), symbols=[])
    return item


def _load_python(path: Path) -> Dict[str, Any]:
    spec = importlib.util.spec_from_file_location(f"qt_strategy_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not callable(getattr(module, "build_strategy", None)):
        raise SpecError(f"{path.name} must define build_strategy()")
    return module.build_strategy()


def list_strategies() -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for path in sorted((strategies_dir() / "json").glob("*.json")):
        try:
            items.append(_summary(f"json:{path.name}", "JSON file", json.loads(path.read_text(encoding="utf-8"))))
        except (ValueError, OSError) as exc:
            items.append({"id": f"json:{path.name}", "source": "JSON file", "name": path.name, "supported": False, "problem": str(exc), "symbols": []})
    for path in sorted((strategies_dir() / "py").glob("*.py")):
        try:
            items.append(_summary(f"py:{path.name}", "Python file", _load_python(path)))
        except Exception as exc:  # a broken user file must not take down the app
            items.append({"id": f"py:{path.name}", "source": "Python file", "name": path.name, "supported": False, "problem": str(exc), "symbols": []})
    return items


def get_strategy(identifier: str) -> Dict[str, Any]:
    kind, _, name = identifier.partition(":")
    if kind not in ("json", "py") or Path(name).name != name or not name:
        raise SpecError("Unknown strategy")
    path = strategies_dir() / kind / name
    if not path.is_file():
        raise SpecError("Strategy file was not found")
    return unwrap(json.loads(path.read_text(encoding="utf-8"))) if kind == "json" else _load_python(path)


def _split_version(name: str) -> Tuple[str, int]:
    """'delta 0dte v3' becomes ('delta 0dte', 3). A name without a version is version 1."""
    match = re.fullmatch(r"(.*\S)\s+v(\d+)", name.strip(), flags=re.IGNORECASE)
    return (match.group(1), int(match.group(2))) if match else (name.strip(), 1)


def _settings_only(document: Dict[str, Any]) -> str:
    body = dict(unwrap(document))
    body.pop("name", None)
    return json.dumps(body, sort_keys=True)


def save_strategy(document: Dict[str, Any]) -> Dict[str, Any]:
    """Save as a new JSON file. Earlier versions are never overwritten."""
    spec = parse_strategy(document)
    base, _ = _split_version(spec.name)
    folder = strategies_dir() / "json"
    folder.mkdir(parents=True, exist_ok=True)
    latest = 0
    for path in sorted(folder.glob("*.json")):
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        saved_base, saved_version = _split_version(str(unwrap(saved).get("name") or ""))
        if saved_base.lower() != base.lower():
            continue
        if _settings_only(saved) == _settings_only(document):
            return {"id": f"json:{path.name}", "name": unwrap(saved)["name"], "created": False}
        latest = max(latest, saved_version)
    name = f"{base} v{latest + 1}" if latest else base
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "strategy"
    target, copy = folder / f"{slug}.strategy.json", 2
    while target.exists():
        target, copy = folder / f"{slug}-{copy}.strategy.json", copy + 1
    payload = {"format": "bt-strategy-config", "version": 1, "strategy": {**unwrap(document), "name": name}}
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return {"id": f"json:{target.name}", "name": name, "created": True}


def import_file(filename: str, document: Dict[str, Any]) -> Dict[str, Any]:
    """An uploaded strategy file, kept as it is under its own file name (only its folder part is dropped).
    The same settings uploaded again reuse that file; different settings get a new file and never overwrite."""
    spec = parse_strategy(document)
    name = Path(str(filename).replace("\\", "/")).name
    lower = name.lower()
    ending = ".strategy.json" if lower.endswith(".strategy.json") else ".json" if lower.endswith(".json") else None
    if ending is None or len(name) <= len(ending):
        raise SpecError("Choose a strategy file ending in .json")
    stem = name[: -len(ending)]
    folder = strategies_dir() / "json"
    folder.mkdir(parents=True, exist_ok=True)
    target, copy = folder / name, 2
    while target.exists():
        try:
            kept = json.loads(target.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            kept = None
        if isinstance(kept, dict) and _settings_only(kept) == _settings_only(document) and str(unwrap(kept).get("name") or "") == spec.name:
            return {"id": f"json:{target.name}", "name": spec.name, "symbols": [s.symbol for s in spec.symbols], "created": False}
        target, copy = folder / f"{stem}-{copy}{ending}", copy + 1
    payload = document if isinstance(document, dict) and "strategy" in document else {"format": "bt-strategy-config", "version": 1, "strategy": unwrap(document)}
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return {"id": f"json:{target.name}", "name": spec.name, "symbols": [s.symbol for s in spec.symbols], "created": True}

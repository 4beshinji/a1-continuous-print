"""Printer credentials are read only for explicit network operations.

The optional ``[gui]`` table holds credential-free startup defaults.
"""

from __future__ import annotations

import math
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class PrinterConfig:
    host: str
    serial: str
    access_code: str = field(repr=False)
    ftps_port: int = 990
    mqtt_port: int = 8883


def load(path: Path) -> PrinterConfig:
    data = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    printer = data.get("printer", {})
    values = {
        key: os.environ.get(f"A1_{key.upper()}", printer.get(key, ""))
        for key in ("host", "serial", "access_code")
    }
    missing = [key for key, value in values.items() if not isinstance(value, str) or not value]
    if missing:
        raise ValueError(f"printer configuration missing: {', '.join(missing)}")
    ports = {key: int(printer.get(key, default)) for key, default in
             (("ftps_port", 990), ("mqtt_port", 8883))}
    if any(not 1 <= port <= 65535 for port in ports.values()):
        raise ValueError("printer ports must be between 1 and 65535")
    return PrinterConfig(**values, **ports)


def load_gui_defaults(path: Path) -> dict:
    """Return validated ``[gui]`` startup defaults without touching ``[printer]``.

    Relative paths are resolved against the configuration file's folder.
    """
    if not path.exists():
        return {}
    table = tomllib.loads(path.read_text(encoding="utf-8")).get("gui", {})
    if not isinstance(table, dict):
        raise ValueError("[gui] must be a table")
    known = {"watch_dirs", "port", "open_browser", "timeout", "between_seconds", "swap_timeout", "swap_job"}
    unknown = sorted(set(table) - known)
    if unknown:
        raise ValueError(f"unknown [gui] setting: {', '.join(unknown)}")
    base = path.resolve().parent
    result: dict = {}
    if "watch_dirs" in table:
        folders = table["watch_dirs"]
        if not isinstance(folders, list) or any(not isinstance(f, str) or not f for f in folders):
            raise ValueError("[gui] watch_dirs must be a list of folder paths")
        result["watch_dirs"] = tuple(base / Path(f).expanduser() for f in folders)
    if "swap_job" in table:
        if not isinstance(table["swap_job"], str) or not table["swap_job"]:
            raise ValueError("[gui] swap_job must be a file path")
        result["swap_job"] = base / Path(table["swap_job"]).expanduser()
    if "port" in table:
        if type(table["port"]) is not int or not 0 <= table["port"] <= 65535:
            raise ValueError("[gui] port must be between 0 and 65535")
        result["port"] = table["port"]
    if "open_browser" in table:
        if type(table["open_browser"]) is not bool:
            raise ValueError("[gui] open_browser must be true or false")
        result["open_browser"] = table["open_browser"]
    for key in ("timeout", "between_seconds", "swap_timeout"):
        if key in table:
            value = table[key]
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"[gui] {key} must be finite and greater than zero")
            result[key] = float(value)
    return result

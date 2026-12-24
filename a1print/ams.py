"""Read the four AMS Lite slots without exposing RFID or device identifiers."""

from __future__ import annotations

import re


def _integer(value, *, base: int = 10) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str):
        try:
            return int(value, base)
        except ValueError:
            pass
    return None


def _text(value) -> str | None:
    if isinstance(value, str):
        return value.strip()[:128] or None
    return None


def _temperature(value) -> int | None:
    number = _integer(value)
    return number if number is not None and 0 < number <= 500 else None


def read_ams_slots(state: dict) -> list[dict] | None:
    """None means unavailable; an empty list means no AMS unit was reported."""
    ams = state.get("ams")
    if not isinstance(ams, dict) or not isinstance(ams.get("ams"), list):
        return None
    connected = _integer(ams.get("ams_exist_bits"), base=16)
    if connected is not None and connected >= 0 and not connected & 1:
        return []
    units = [unit for unit in ams["ams"] if isinstance(unit, dict) and
             _integer(unit.get("id")) == 0]
    if not units:
        return []
    if len(units) != 1 or not isinstance(units[0].get("tray"), list):
        return None
    trays = {}
    for tray in units[0]["tray"]:
        if not isinstance(tray, dict):
            continue
        slot = _integer(tray.get("id"))
        if slot is not None and 0 <= slot < 4:
            if slot in trays:
                return None
            trays[slot] = tray
    bits = _integer(ams.get("tray_exist_bits"), base=16)
    slots = []
    for slot in range(4):
        tray = trays.get(slot, {})
        color = _text(tray.get("tray_color"))
        if color is None or not re.fullmatch(r"[0-9a-fA-F]{8}", color) or color[-2:] == "00":
            color = None
        slots.append({"slot": slot,
                      "present": bool(bits & (1 << slot)) if bits is not None and bits >= 0 else None,
                      "material": _text(tray.get("tray_type")),
                      "color": color.upper() if color else None,
                      "filament_id": _text(tray.get("tray_info_idx")),
                      "nozzle_temp_min": _temperature(tray.get("nozzle_temp_min")),
                      "nozzle_temp_max": _temperature(tray.get("nozzle_temp_max"))})
    return slots

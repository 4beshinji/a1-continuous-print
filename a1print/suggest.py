"""Advisory AMS Lite candidates from slice metadata; nothing here assigns a slot."""

from __future__ import annotations

from pathlib import Path
import re
from xml.etree import ElementTree
import zipfile

MAX_METADATA = 1024 * 1024


def read_project_filaments(source: Path, plates: list[str] | None = None) -> dict:
    """Describe the filaments the selected plates use; unknown stays None, never guessed.

    ``filaments`` lists the 1-based project filament IDs with the sliced type and
    colour. ``count`` is the project palette length when the archive states it.
    """
    info = {"sliced": False, "count": None, "filaments": None}
    if source.suffix.lower() != ".3mf":
        return info
    try:
        with zipfile.ZipFile(source) as archive:
            names = set(archive.namelist())
            info["sliced"] = any(re.fullmatch(r"Metadata/plate_\d+\.gcode", name) for name in names)
            if not info["sliced"] or "Metadata/slice_info.config" not in names:
                return info
            if archive.getinfo("Metadata/slice_info.config").file_size > MAX_METADATA:
                return info
            root = ElementTree.fromstring(archive.read("Metadata/slice_info.config"))
    except (OSError, zipfile.BadZipFile, ElementTree.ParseError, KeyError):
        return info
    selected = None
    if plates is not None:
        selected = {match.group(1) for name in plates
                    if (match := re.search(r"plate_(\d+)", name))}
    found: dict[int, dict] = {}
    try:
        for plate in root.findall("plate"):
            index = next((item.get("value") for item in plate.findall("metadata")
                          if item.get("key") == "index"), None)
            if index is None or not re.fullmatch(r"\d+", index):
                return info
            if f"Metadata/plate_{index}.gcode" not in names or (selected is not None and index not in selected):
                continue
            maps = next((item.get("value") for item in plate.findall("metadata")
                         if item.get("key") == "filament_maps"), None)
            if maps and info["count"] is None:
                info["count"] = len(maps.split())
            for filament in plate.findall("filament"):
                identity = int(filament.attrib["id"])
                if identity < 1 or identity > 256 or float(filament.get("used_m", "0")) <= 0:
                    continue
                kind = (filament.get("type") or "").strip()[:32] or None
                color = (filament.get("color") or "").strip().lstrip("#").upper()
                color = color[:6] if re.fullmatch(r"[0-9A-F]{6}(?:[0-9A-F]{2})?", color) else None
                item = {"id": identity, "type": kind, "color": color}
                previous = found.setdefault(identity, item)
                if previous["type"] != kind:
                    return info
                if previous["color"] != color:
                    previous["color"] = None
    except (KeyError, ValueError):
        return info
    if found:
        info["filaments"] = [found[key] for key in sorted(found)]
    return info


def _matches(filament: dict, slot: dict) -> bool:
    return (slot.get("present") is not False and bool(slot.get("material")) and bool(filament.get("type"))
            and slot["material"].upper() == filament["type"].upper())


def suggest_mapping(filaments: list[dict] | None, slots: list[dict] | None) -> dict | None:
    """Propose slots by reported material, preferring an equal colour.

    The result is advice for a person to accept. A filament whose material fits
    several slots without a colour match gets no candidate.
    """
    if not filaments or not slots:
        return None
    items, taken = [], set()
    for filament in filaments:
        same_material = [slot for slot in slots if _matches(filament, slot)]
        same_color = [slot for slot in same_material
                      if filament.get("color") and (slot.get("color") or "")[:6] == filament["color"]]
        slot, basis = None, "none"
        if same_color:
            # Slots reporting the same material and colour are interchangeable.
            slot = next((s["slot"] for s in same_color if s["slot"] not in taken), same_color[0]["slot"])
            basis = "exact"
        elif len(same_material) == 1:
            slot, basis = same_material[0]["slot"], "material"
        elif same_material:
            basis = "choose"
        if slot is not None:
            taken.add(slot)
        items.append({"id": filament["id"], "slot": slot, "basis": basis})
    mapping = [-1] * max(f["id"] for f in filaments)
    for item in items:
        if item["slot"] is not None:
            mapping[item["id"] - 1] = item["slot"]
    return {"mapping": mapping, "items": items}


def review_assignment(info: dict, use_ams: bool, mapping: tuple[int, ...],
                      slots: list[dict] | None) -> tuple[list[int], list[dict]]:
    """Return filament IDs still lacking a source, and conflicts with reported slots."""
    filaments = info.get("filaments")
    if not filaments:
        return [], []
    if not use_ams:
        # A single external spool can only feed a single-filament project.
        multiple = len(filaments) > 1 or (info.get("count") or 1) > 1
        return ([f["id"] for f in filaments] if multiple else []), []
    unassigned = [f["id"] for f in filaments if f["id"] > len(mapping) or mapping[f["id"] - 1] < 0]
    warnings = []
    by_slot = {slot["slot"]: slot for slot in slots or []}
    for filament in filaments:
        if filament["id"] in unassigned:
            continue
        slot = by_slot.get(mapping[filament["id"] - 1])
        if slot is None:
            continue
        if slot.get("present") is False:
            warnings.append({"id": filament["id"], "slot": slot["slot"], "problem": "empty"})
        elif slot.get("material") and filament.get("type") and slot["material"].upper() != filament["type"].upper():
            warnings.append({"id": filament["id"], "slot": slot["slot"], "problem": "material",
                             "expected": filament["type"], "loaded": slot["material"]})
    return unassigned, warnings

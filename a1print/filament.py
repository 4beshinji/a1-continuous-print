"""Explicit AMS Lite assignments, indexed by the project's filament number."""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
from xml.etree import ElementTree
from zipfile import ZipFile


def validate_mapping(mapping: tuple[int, ...]) -> None:
    if any(type(slot) is not int or slot not in {-1, 0, 1, 2, 3} for slot in mapping):
        raise ValueError("AMS Lite mapping must contain slots 0–3 or -1 for unused filaments")


def validate_usage(usage: tuple[float, ...]) -> None:
    if not usage or any(not math.isfinite(v) or v < 0 for v in usage) or not any(usage):
        raise ValueError("filament usage must be finite, nonnegative and not all zero")


def parse_mapping(value: str) -> tuple[int, ...]:
    try:
        mapping = tuple(int(part.strip()) for part in value.split(","))
    except ValueError as exc:
        raise ValueError("AMS mapping must be a comma-separated list, e.g. 0,2") from exc
    validate_mapping(mapping)
    return mapping


def read_filament_usage(text: str) -> list[tuple[float, ...]]:
    """Read indexed usage, including Studio's compact used-filament header."""
    amounts = re.findall(r"^;\s*filament used \[mm\]\s*=\s*(.+)$", text, re.M)
    if amounts:
        return [tuple(float(v.strip()) for v in amount.split(",")) for amount in amounts]

    # The compact format observed in 2.8.4.57 lists 1-based used filament IDs and
    # their lengths in the same order ("1,3" with "1607.54,228.32"). Lengths are
    # assigned only when both lists pair up one to one.
    # Keep every project palette entry so filament 3 never becomes filament 1.
    headers = {
        "identity": re.findall(r"^;\s*filament\s*:\s*(.+)$", text, re.M),
        "length": re.findall(r"^;\s*total filament length \[mm\]\s*:\s*(.+)$", text, re.M),
        "palette": re.findall(r"^;\s*filament_type\s*=\s*(.+)$", text, re.M),
    }
    if any(not values for values in headers.values()):
        raise ValueError("filament usage metadata missing")
    if any(len(set(values)) != 1 for values in headers.values()):
        raise ValueError("conflicting filament usage metadata")
    identities = [value.strip() for value in headers["identity"][0].split(",")]
    palette = [kind.strip() for kind in headers["palette"][0].split(";")]
    if any(not re.fullmatch(r"[1-9][0-9]*", value) for value in identities) or not all(palette):
        raise ValueError("compact filament usage requires explicit project filament IDs and palette")
    indices = [int(value) - 1 for value in identities]
    if len(set(indices)) != len(indices):
        raise ValueError("compact filament usage repeats a project filament ID")
    if max(indices) >= len(palette):
        raise ValueError("compact filament ID is outside the project palette")
    lengths = [float(value) for value in headers["length"][0].split(",")]
    if len(lengths) != len(indices):
        raise ValueError("compact filament usage requires one length per project filament ID")
    if any(not math.isfinite(amount) or amount <= 0 for amount in lengths):
        raise ValueError("filament usage must be finite and positive")
    usage = [0.0] * len(palette)
    for index, amount in zip(indices, lengths):
        usage[index] = amount
    return [tuple(usage)]


def check_slice_filaments(archive: ZipFile, plate_path: str, usage: tuple[float, ...]) -> None:
    """Cross-check explicit 1-based filament IDs when Studio supplies slice info."""
    if "Metadata/slice_info.config" not in archive.namelist():
        return
    root = ElementTree.fromstring(archive.read("Metadata/slice_info.config"))
    index = re.fullmatch(r"Metadata/plate_(\d+)\.gcode", plate_path).group(1)
    plates = [plate for plate in root.findall("plate") if any(
        item.get("key") == "index" and item.get("value") == index
        for item in plate.findall("metadata"))]
    if len(plates) != 1:
        raise ValueError("slice info must identify exactly one matching plate")
    used, seen = set(), set()
    for filament in plates[0].findall("filament"):
        identity, amount = int(filament.attrib["id"]), float(filament.attrib["used_m"])
        if identity in seen or not 1 <= identity <= len(usage) or not math.isfinite(amount) or amount < 0:
            raise ValueError("invalid slice-info filament ID or usage")
        seen.add(identity)
        if amount > 0:
            used.add(identity)
    if used != {i + 1 for i, amount in enumerate(usage) if amount > 0}:
        raise ValueError("slice-info filament IDs disagree with G-code usage")


@dataclass(frozen=True)
class FilamentSettings:
    use_ams: bool = False
    mapping: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        if type(self.use_ams) is not bool:
            raise ValueError("use_ams must be true or false")
        validate_mapping(self.mapping)
        if not self.use_ams and self.mapping:
            raise ValueError("AMS mapping requires AMS Lite mode")

    def mapping_for(self, usage: tuple[float, ...]) -> tuple[int, ...]:
        """Keep unused indices as -1; never compact the project's palette."""
        validate_usage(usage)
        if not self.use_ams:
            if len(usage) != 1:
                raise ValueError("multiple filament entries require AMS Lite mapping")
            return ()
        result = tuple(self.mapping[i] if i < len(self.mapping) and amount > 0 else -1
                       for i, amount in enumerate(usage))
        missing = [str(i + 1) for i, amount in enumerate(usage) if amount > 0 and result[i] < 0]
        if missing:
            raise ValueError(f"AMS Lite slot not assigned for filament(s): {', '.join(missing)}")
        return result

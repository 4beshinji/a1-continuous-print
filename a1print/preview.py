"""Optional display metadata; absent or ambiguous estimates remain unknown."""

from __future__ import annotations

import base64
import re
from zipfile import ZipFile


def estimated_seconds(text: str) -> int | None:
    """Read total normal-mode duration, without guessing from model-only time."""
    values = re.findall(
        r"(?:^|;)\s*;?\s*(?:estimated printing time \(normal mode\)\s*=|total estimated time\s*:)\s*([^;\r\n]+)",
        text, re.M)
    durations = []
    for value in values:
        value = value.strip()
        if not re.fullmatch(r"(?:\d+\s*[dhms]\s*)+", value):
            return None
        units = re.findall(r"(\d+)\s*([dhms])", value)
        if len({unit for _, unit in units}) != len(units):
            return None
        durations.append(sum(int(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit]
                             for n, unit in units))
    return durations[0] if durations and len(set(durations)) == 1 and durations[0] > 0 else None


def plate_preview(archive: ZipFile, plate: str, text: str) -> tuple[int | None, str | None]:
    """Use only a bounded PNG belonging to this plate, never another plate's image."""
    thumbnail = None
    name = plate.removesuffix(".gcode") + ".png"
    if name in archive.namelist():
        info = archive.getinfo(name)
        if info.file_size <= 512 * 1024:
            raw = archive.read(name)
            if raw.startswith(b"\x89PNG\r\n\x1a\n"):
                thumbnail = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    return estimated_seconds(text), thumbnail

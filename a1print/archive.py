"""Hash immutable print archives and validate sliced 3MF inputs offline."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import zipfile

MAX_ARCHIVE = 512 * 1024 * 1024
MAX_EXPANDED = 2 * 1024 * 1024 * 1024


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def check_archive(path: Path) -> None:
    """Reject truncated, encrypted, oversized or unsliced archives before registration."""
    if not 0 < path.stat().st_size <= MAX_ARCHIVE:
        raise ValueError("archive must be between 1 byte and 512 MiB")
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            if (len(members) > 10000 or sum(m.file_size for m in members) > MAX_EXPANDED
                    or any(m.flag_bits & 1 for m in members)):
                raise ValueError("archive contents exceed validation limits")
            names = [m.filename for m in members]
            if len(names) != len(set(names)):
                raise ValueError("duplicate archive members")
            if not any(re.fullmatch(r'Metadata/plate_[1-9]\d*\.gcode', n) for n in names):
                raise ValueError("send an already sliced 3MF archive")
            if archive.testzip() is not None:
                raise ValueError("archive checksum failed")
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError) as exc:
        raise ValueError("invalid or incomplete 3MF archive") from exc

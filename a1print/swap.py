"""Use a supplied vendor standalone swap archive without rewriting its G-code."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
from io import BytesIO
import re
from pathlib import Path
from threading import Event
import zipfile

from .monitor import Monitor
from .slicer import Job
from .submit import submit_job


# Supplied TL-Swap A1 kit: both root and software copies are byte-identical.
# This is a distinct vendor job, not the embedded end-G-code macro. It includes
# retraction and literal template lines; we intentionally do not interpret/edit it.
VENDOR_ARCHIVE_SHA256 = "59c0b8aa9d84ed103f8060611e2ace748b48aecb0eeddf7c688fe9de4fcfaea6"


def default_swap_source() -> Path | None:
    """Find the supplied kit only at its known project location."""
    candidates = (Path.cwd(), Path(__file__).resolve().parent.parent)
    for root in candidates:
        source = root / "TL swap A1 kit" / "A1 auto-swap test Gcode.3mf"
        if source.is_file():
            return source
    return None


def prepare_swap(source: Path, output: Path) -> Job:
    """Stage the recognized original vendor archive without rewriting any bytes."""
    if source.suffix.lower() != ".3mf":
        raise ValueError("standalone Swap requires the original vendor .3mf archive")
    raw = source.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != VENDOR_ARCHIVE_SHA256:
        raise ValueError("unrecognized Swap archive; use the supplied A1 auto-swap test Gcode.3mf unchanged")
    with zipfile.ZipFile(BytesIO(raw)) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError("duplicate archive entries in Swap job")
        plates = [name for name in names if re.fullmatch(r"Metadata/plate_[1-9]\d*\.gcode", name)]
        if len(plates) != 1:
            raise ValueError("Swap archive must contain exactly one sliced plate")
    output.mkdir(parents=True, exist_ok=True)
    staged = output / "swap.gcode.3mf"
    if staged.exists():
        if staged.read_bytes() != raw:
            raise ValueError("prepared Swap archive changed after validation")
    else:
        staged.write_bytes(raw)
    return Job(source.resolve(), staged, plates[0], kind="swap",
               sha256=digest)


def run_swap(
    job: Job, printer, run_id: str, *, sequence: int = 1, timeout: float = 600,
    stop: Event | None = None, emit: Callable[[dict], None] = lambda e: None,
    speed_percent: int | None = None,
) -> None:
    """Submit a standalone exchange and require its own active -> FINISH reports."""
    if job.kind != "swap" or not job.sha256:
        raise ValueError("a validated standalone Swap job is required")
    remote = f"a1q_{run_id}_swap_{sequence:04d}.gcode.3mf"
    task = submit_job(job, printer, remote, stop=stop, on_start=lambda: emit({
        "event": "swap_starting", "sequence": sequence}))
    # Once sent, cancellation prevents later actions but does not interrupt Swap.
    Monitor(printer).wait(task, timeout, on_status=lambda state: emit({
        "event": "status", "operation": "swap", "status": state}),
                          speed_percent=speed_percent, on_event=emit)
    emit({"event": "swap_finished", "sequence": sequence})

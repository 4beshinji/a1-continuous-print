"""Upload and start one prepared job; monitoring is a separate responsibility."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from threading import Event
from typing import Protocol

from .archive import sha256
from .monitor import check_stop
from .slicer import Job


class Submission(Protocol):
    def ensure_idle(self) -> None: ...
    def upload(self, archive: Path, remote_name: str) -> None: ...
    def reset_reports(self) -> None: ...
    def start(self, remote_name: str, plate: str, *, use_ams: bool = False,
              ams_mapping: tuple[int, ...] = ()) -> None: ...
    def start_swap(self, remote_name: str, plate: str) -> None: ...


def submit_job(
    job: Job, printer: Submission, remote: str, *, stop: Event | None = None,
    on_start: Callable[[], None] | None = None,
) -> str:
    """Send exactly once; recheck idle and cancellation after the upload."""
    check_stop(stop)
    if job.sha256 and sha256(job.archive) != job.sha256:
        raise ValueError("prepared archive changed after validation")
    printer.ensure_idle()
    check_stop(stop)
    printer.upload(job.archive, remote)
    printer.ensure_idle()
    check_stop(stop)
    printer.reset_reports()
    if on_start is not None:
        on_start()
    check_stop(stop)
    if job.kind == "swap":
        printer.start_swap(remote, job.plate)
    elif job.use_ams:
        printer.start(remote, job.plate, use_ams=True, ams_mapping=job.ams_mapping)
    else:
        printer.start(remote, job.plate)
    return remote.removesuffix(".gcode.3mf")

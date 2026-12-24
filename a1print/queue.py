"""Coordinate independent print submission, monitoring, and standalone Swap."""

from __future__ import annotations

import time
from collections.abc import Callable
from threading import Event

from .filament import FilamentSettings
from .monitor import ACTIVE, Monitor, check_stop, public_status
from .slicer import Job
from .submit import submit_job
from .swap import run_swap
from .speed import speed_level


def validate_queue(
    jobs: list[Job], *, swap_job: Job | None,
    wait_current: bool, current_swap: str | None, swap_after_last: bool,
) -> None:
    """Reject contradictory modes before any printer connection or upload."""
    if any(job.kind != "print" for job in jobs):
        raise ValueError("queue inputs must be print jobs")
    for job in jobs:
        if job.speed_percent is not None:
            speed_level(job.speed_percent)
        settings = FilamentSettings(job.use_ams, job.ams_mapping)
        if job.use_ams and settings.mapping_for(job.filament_usage) != job.ams_mapping:
            raise ValueError("prepared AMS mapping does not match the plate's filament usage")
    if wait_current and current_swap not in {"none", "embedded"}:
        raise ValueError("declare whether the current print already contains Swap")
    if not wait_current and current_swap is not None:
        raise ValueError("current Swap declaration requires --wait-current")
    needs_swap = len(jobs) > 1 or swap_after_last or (
        wait_current and current_swap == "none")
    if needs_swap and (swap_job is None or swap_job.kind != "swap" or not swap_job.sha256):
        raise ValueError("a validated standalone Swap archive is required")
    if not jobs and not wait_current:
        raise ValueError("no print jobs or active-job handoff requested")


def run_queue(
    jobs: list[Job], printer, run_id: str, *, timeout: float,
    between_seconds: float, emit: Callable[[dict], None],
    stop: Event | None = None, swap_job: Job | None = None,
    wait_current: bool = False,
    current_swap: str | None = None, swap_after_last: bool = False,
    swap_timeout: float = 600,
) -> None:
    validate_queue(jobs, swap_job=swap_job,
                   wait_current=wait_current, current_swap=current_swap,
                   swap_after_last=swap_after_last)
    monitor = Monitor(printer)
    swaps = 0

    def exchange() -> None:
        nonlocal swaps
        check_stop(stop)
        swaps += 1
        run_swap(swap_job, printer, run_id, sequence=swaps, timeout=swap_timeout,
                 stop=stop, emit=emit,
                 speed_percent=100 if any(j.speed_percent is not None for j in jobs) else None)
        check_stop(stop)
        if stop is None:
            time.sleep(between_seconds)
        elif stop.wait(between_seconds):
            check_stop(stop)

    if wait_current:
        initial = monitor.snapshot(stop=stop)
        if initial.get("gcode_state") not in ACTIVE:
            raise RuntimeError("no active print to adopt; nothing will be started")
        emit({"event": "waiting_current", "status": public_status(initial)})
        monitor.wait(initial["subtask_name"], timeout, initial=initial, stop=stop,
                     on_event=emit,
                     on_status=lambda state: emit({"event": "status", "operation": "current", "status": state}))
        emit({"event": "current_finished"})
        check_stop(stop)
        if current_swap == "none":
            exchange()

    for index, job in enumerate(jobs, 1):
        check_stop(stop)
        remote = f"a1q_{run_id}_{index:04d}.gcode.3mf"
        task = submit_job(job, printer, remote, stop=stop, on_start=lambda: emit({
            "event": "starting", "index": index, "source": str(job.source), "plate": job.plate,
            "speed_percent": job.speed_percent}))
        # Let an already submitted print finish; cancellation suppresses Swap/next.
        monitor.wait(task, timeout, on_status=lambda state: emit({
            "event": "status", "operation": "print", "index": index, "status": state}),
                     speed_percent=job.speed_percent, wait_for_layer=True, on_event=emit)
        emit({"event": "finished", "index": index})
        check_stop(stop)
        if index < len(jobs) or swap_after_last:
            exchange()

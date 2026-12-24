"""Read-only printer monitoring and job-specific completion correlation."""

from __future__ import annotations

from collections.abc import Callable
from threading import Event
import time
from typing import Protocol

from .ams import read_ams_slots
from .speed import speed_level

ACTIVE = {"PREPARE", "RUNNING", "SLICING"}
IDLE = {"IDLE", "FINISH"}


class QueueStopped(Exception):
    """Stop the coordinator without cancelling a physical printer operation."""


class MonitoringError(RuntimeError):
    """A fixed monitor diagnostic with a public, credential-free snapshot."""

    def __init__(self, message: str, state: dict):
        super().__init__(message)
        self.status = public_status(state)


def check_stop(stop: Event | None) -> None:
    if stop is not None and stop.is_set():
        raise QueueStopped("no further jobs will start")


class Reports(Protocol):
    def reset_reports(self) -> None: ...
    def request_status(self) -> None: ...
    def read_report(self) -> dict: ...
    def set_speed(self, percent: int) -> None: ...


def _update_state(state: dict, report: dict) -> None:
    """Preserve AMS inventory when a delta only changes its presence bits."""
    previous_ams = state.get("ams")
    state.update(report)
    if (report.get("msg") != 0 and isinstance(previous_ams, dict) and
            isinstance(report.get("ams"), dict)):
        state["ams"] = previous_ams | report["ams"]


class Completion:
    """Require observed activity and reject a changed job, even with the same name."""

    def __init__(self, task: str):
        self.task = task
        self.state: dict = {}
        self.seen_active = False
        self.identity: dict = {}

    def update(self, report: dict) -> bool:
        _update_state(self.state, report)
        if self.state.get("print_error"):
            raise MonitoringError("printer reported a print error", self.state)
        task, status = self.state.get("subtask_name"), self.state.get("gcode_state")
        if task != self.task:
            if self.seen_active or status in ACTIVE | {"PAUSE"}:
                raise MonitoringError("printer is reporting a different or unidentified job", self.state)
            return False
        if status in {"FAILED", "PAUSE"}:
            raise MonitoringError(f"print stopped in {status}; queue will not advance", self.state)
        if self.seen_active and status == "IDLE":
            raise MonitoringError("print became idle without confirmed completion", self.state)
        if self.seen_active:
            for key, value in self.identity.items():
                if key in report and report[key] != value:
                    # A1 clears the SD file field on FINISH. Keep task IDs pinned:
                    # a nonempty replacement or clearing while active is unsafe.
                    if key == "gcode_file" and status == "FINISH" and report[key] == "":
                        continue
                    raise MonitoringError("printer job identity changed", self.state)
        if status in ACTIVE:
            if not self.seen_active:
                self.identity = {key: self.state[key] for key in
                                 ("task_id", "subtask_id", "gcode_file")
                                 if self.state.get(key) not in (None, "", "0", 0)}
            for key in ("task_id", "subtask_id", "gcode_file"):
                value = self.state.get(key)
                if key not in self.identity and value not in (None, "", "0", 0):
                    self.identity[key] = value
            self.seen_active = True
        return self.seen_active and status == "FINISH"


def public_status(state: dict) -> dict:
    """Expose useful telemetry without device identifiers or arbitrary report data."""
    fields = ("gcode_state", "subtask_name", "mc_percent", "mc_remaining_time",
              "layer_num", "total_layer_num", "bed_temper", "bed_target_temper",
              "nozzle_temper", "nozzle_target_temper", "print_error", "spd_lvl", "spd_mag")
    result = {key: state[key] for key in fields if key in state}
    if "ams" in state:
        result["ams_slots"] = read_ams_slots(state)
    return result


class Monitor:
    def __init__(self, printer: Reports):
        self.printer = printer

    def snapshot(self, *, timeout: float = 15, stop: Event | None = None,
                 include_ams: bool = False, require_full: bool = False) -> dict:
        """Request fresh state without assuming that the printer is idle."""
        check_stop(stop)
        self.printer.reset_reports()
        self.printer.request_status()
        state: dict = {}
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            check_stop(stop)
            report = self.printer.read_report()
            _update_state(state, report)
            if require_full and report.get("msg") != 0:
                continue
            status = state.get("gcode_state")
            # Active-job adoption needs a name, not an unidentified delta.
            if status in IDLE | {"FAILED", "PAUSE"} or (status in ACTIVE and state.get("subtask_name")):
                # A delta may precede the requested full pushall reply.
                if (not include_ams or read_ams_slots(state) is not None or report.get("msg") == 0 or
                        ("command" not in report and "gcode_state" in report)):
                    return state
        raise TimeoutError("no fresh printer status")

    def idle(self) -> None:
        state = self.snapshot()
        if state.get("print_error"):
            raise RuntimeError("printer has an unresolved error")
        if state["gcode_state"] not in IDLE:
            raise RuntimeError("printer is not idle")

    def wait(
        self, task: str, timeout: float, *, initial: dict | None = None,
        stop: Event | None = None, on_status: Callable[[dict], None] | None = None,
        speed_percent: int | None = None,
        wait_for_layer: bool = False,
        on_event: Callable[[dict], None] | None = None,
    ) -> None:
        """Observe this job only; never start or retry a printer job."""
        completion = Completion(task)
        target_speed = speed_level(speed_percent) if speed_percent is not None else None
        speed_sent_at: float | None = None
        speed_confirmed = target_speed is None
        speed_warning_sent = False
        if initial is not None:
            if initial.get("gcode_state") not in ACTIVE or initial.get("subtask_name") != task:
                raise ValueError("only a confirmed active job can be adopted")
            completion.update(initial)
        deadline = time.monotonic() + timeout
        start_deadline = time.monotonic() + min(120, timeout)
        last_report = time.monotonic()
        next_push = 0.0

        def recover_connection() -> dict:
            reconnect = getattr(self.printer, "reconnect_for_monitoring", None)
            if reconnect is None:
                raise ConnectionError("monitoring reconnection is unavailable")
            for attempt in range(1, 4):
                check_stop(stop)
                if time.monotonic() >= deadline:
                    break
                if on_event is not None:
                    on_event({"event": "monitor_reconnecting", "attempt": attempt})
                try:
                    reconnect()
                    state = self.snapshot(timeout=min(15, max(0, deadline - time.monotonic())),
                                          stop=stop, require_full=True)
                except (OSError, TimeoutError):
                    if attempt < 3:
                        if stop is None:
                            time.sleep(2)
                        elif stop.wait(2):
                            check_stop(stop)
                    continue
                if on_event is not None:
                    on_event({"event": "monitor_reconnected", "attempt": attempt,
                              "status": public_status(state)})
                return state
            raise MonitoringError("printer monitoring reconnection failed; queue will not advance",
                                  completion.state)

        while time.monotonic() < deadline:
            check_stop(stop)
            now = time.monotonic()
            try:
                if now >= next_push:
                    self.printer.request_status()
                    next_push = now + 5
                report = self.printer.read_report()
            except OSError:
                if getattr(self.printer, "reconnect_for_monitoring", None) is None:
                    raise
                report = recover_connection()
                next_push = time.monotonic() + 5
            if not report and time.monotonic() - last_report > 30:
                if getattr(self.printer, "reconnect_for_monitoring", None) is None:
                    raise TimeoutError("printer telemetry lost")
                report = recover_connection()
                next_push = time.monotonic() + 5
            if report:
                last_report = time.monotonic()
                finished = completion.update(report)
                # Completion.update pins the task and identity before any write.
                # Wait for RUNNING so an idle, stale or preparation report cannot
                # change the speed of an unrelated print. Send once; speed
                # confirmation is diagnostic and never gates job completion.
                running = (completion.state.get("subtask_name") == task
                           and completion.state.get("gcode_state") == "RUNNING")
                layer = completion.state.get("layer_num")
                printing = running and (not wait_for_layer or (type(layer) is int and layer > 0))
                if target_speed is not None and printing:
                    if speed_sent_at is None:
                        check_stop(stop)
                        speed_sent_at = time.monotonic()
                        try:
                            self.printer.set_speed(speed_percent)
                        except OSError:
                            speed_warning_sent = True
                            if on_event is not None:
                                on_event({"event": "speed_request_failed", "requested_percent": speed_percent,
                                          "status": public_status(completion.state)})
                    elif (completion.state.get("spd_lvl") == target_speed
                          and (not wait_for_layer or completion.state.get("spd_mag") == speed_percent)
                          and ("spd_lvl" in report or "spd_mag" in report)):
                        speed_confirmed = True
                if on_status is not None:
                    status = public_status(completion.state)
                    if "ams" not in report:
                        status.pop("ams_slots", None)
                    on_status(status)
                if finished:
                    if not speed_confirmed and not speed_warning_sent and on_event is not None:
                        on_event({"event": "speed_unconfirmed", "requested_percent": speed_percent,
                                  "status": public_status(completion.state)})
                    return
            if (speed_sent_at is not None and not speed_confirmed and not speed_warning_sent
                    and time.monotonic() - speed_sent_at > 15):
                speed_warning_sent = True
                if on_event is not None:
                    on_event({"event": "speed_unconfirmed", "requested_percent": speed_percent,
                              "status": public_status(completion.state)})
            if not completion.seen_active and time.monotonic() >= start_deadline:
                raise TimeoutError("start not confirmed; no retry")
            if time.monotonic() - last_report > 30:
                raise TimeoutError("printer telemetry lost")
        raise TimeoutError("print completion not confirmed")

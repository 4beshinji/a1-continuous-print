from __future__ import annotations

from dataclasses import replace
import hashlib
from pathlib import Path
from threading import Event
import zipfile

import pytest

from a1print import orchestrator
from a1print.monitor import Completion, Monitor, QueueStopped
from a1print.queue import run_queue
from a1print.slicer import Job, prepare
from a1print.submit import submit_job
from a1print.swap import VENDOR_ARCHIVE_SHA256, default_swap_source, prepare_swap, run_swap
from test_queue import FakePrinter, archive, embedded_gcode


def job(tmp_path):
    return Job(tmp_path / "input", tmp_path / "copy", "Metadata/plate_1.gcode")


def execute(jobs, printer, **kwargs):
    run_queue(jobs, printer, "test", timeout=10, between_seconds=0,
              emit=kwargs.pop("emit", lambda e: None), **kwargs)


def test_vendor_copy_is_unchanged_and_mutation_is_rejected(tmp_path, vendor_archive):
    swap = prepare_swap(vendor_archive, tmp_path / "staged")
    original = vendor_archive.read_bytes()
    assert swap.kind == "swap"
    assert swap.archive.read_bytes() == original
    assert swap.sha256 == hashlib.sha256(original).hexdigest()
    vendor_archive.write_bytes(original + b"changed")
    assert swap.archive.read_bytes() == original
    with pytest.raises(ValueError, match="unrecognized"):
        prepare_swap(vendor_archive, tmp_path / "other")
    assert not (tmp_path / "other").exists()


def test_supplied_real_vendor_archive_matches_reference_without_edits(tmp_path):
    source = default_swap_source()
    if source is None:
        pytest.skip("local vendor kit is intentionally not distributed")
    assert hashlib.sha256(source.read_bytes()).hexdigest() == VENDOR_ARCHIVE_SHA256
    swap = prepare_swap(source, tmp_path / "real")
    assert swap.archive.read_bytes() == source.read_bytes()
    assert swap.plate == "Metadata/plate_1.gcode"


def test_arbitrary_print_file_is_not_accepted_as_vendor_swap(tmp_path):
    source = archive(tmp_path / "print.3mf")
    with pytest.raises(ValueError, match="unrecognized"):
        prepare_swap(source, tmp_path / "swap")


def test_print_queue_rejects_embedded_swap(tmp_path):
    source = tmp_path / "embedded.3mf"
    with zipfile.ZipFile(source, "w") as z:
        z.writestr("Metadata/plate_1.gcode", embedded_gcode() + "; filament used [mm] = 20\n")
    with pytest.raises(ValueError, match="contains TL-Swap"):
        prepare([source], tmp_path / "standalone", executable="unused")


def test_missing_swap_blocks_continuous_print_before_any_operations(tmp_path):
    printer = FakePrinter()
    with pytest.raises(ValueError, match="validated standalone"):
        execute([job(tmp_path)] * 2, printer)
    assert printer.calls == []


@pytest.mark.parametrize("last,starts", [(False, 1), (True, 2)])
def test_last_swap_is_optional(tmp_path, vendor_archive, last, starts):
    swap = prepare_swap(vendor_archive, tmp_path / "swap")
    printer = FakePrinter()
    execute([job(tmp_path)], printer, swap_job=swap, swap_after_last=last)
    assert printer.calls.count("start") == starts


def test_failed_swap_does_not_start_next_print(tmp_path, vendor_archive):
    swap = prepare_swap(vendor_archive, tmp_path / "swap")
    printer = FakePrinter(fail_at=2)
    with pytest.raises(TimeoutError):
        execute([job(tmp_path)] * 2, printer, swap_job=swap)
    assert printer.calls.count("start") == 2
    assert printer.calls.count("finish") == 1


def test_disconnect_at_print_end_recovers_then_swaps_and_starts_next(tmp_path, vendor_archive):
    class DisconnectPrinter(FakePrinter):
        disconnected = False

        def read_report(self):
            if (self.calls.count("start") == 1 and not self.disconnected
                    and self.reports and self.reports[0].get("gcode_state") == "FINISH"):
                self.disconnected = True
                raise ConnectionError("connection lost before FINISH")
            return super().read_report()

        def reconnect_for_monitoring(self):
            self.calls.append("reconnect")
            self.awaiting_full_status = True

        def request_status(self):
            if getattr(self, "awaiting_full_status", False):
                self.awaiting_full_status = False
                self.reports = [{"msg": 0, "subtask_name": "a1q_test_0001",
                                 "gcode_state": "FINISH"}]
            else:
                super().request_status()

    printer = DisconnectPrinter()
    events = []
    swap = prepare_swap(vendor_archive, tmp_path / "swap")
    execute([job(tmp_path)] * 2, printer, swap_job=swap, emit=events.append)
    assert printer.calls.count("start") == printer.calls.count("finish") == 3
    assert printer.calls.count("reconnect") == 1
    assert [e["event"] for e in events if e["event"] != "status"] == [
        "starting", "monitor_reconnecting", "monitor_reconnected", "finished",
        "swap_starting", "swap_finished", "starting", "finished"]


def test_staged_data_change_blocks_physical_start(tmp_path):
    source = archive(tmp_path / "source.3mf")
    prepared = prepare([source], tmp_path / "out", executable="unused")[0]
    prepared.archive.write_bytes(b"mutated")
    printer = FakePrinter()
    with pytest.raises(ValueError, match="changed"):
        submit_job(prepared, printer, "test.gcode.3mf")
    assert printer.calls == []


class AdoptPrinter(FakePrinter):
    def __init__(self, status="RUNNING", end=None):
        super().__init__()
        self.adopted = False
        self.status = status
        self.end = end or {"gcode_state": "FINISH"}

    def request_status(self):
        if not self.adopted:
            self.adopted = True
            self.reports = [{"gcode_state": self.status, "subtask_name": "current",
                             "task_id": "original"}, self.end]
        else:
            super().request_status()


@pytest.mark.parametrize("current,starts", [("none", 2), ("embedded", 1)])
def test_adopts_current_without_resubmission_or_double_swap(tmp_path, vendor_archive, current, starts):
    swap = prepare_swap(vendor_archive, tmp_path / "swap")
    printer = AdoptPrinter()
    execute([job(tmp_path)], printer, swap_job=swap, wait_current=True, current_swap=current)
    assert printer.calls[0] == "finish"  # no upload/start before the original ends
    assert printer.calls.count("start") == starts


def test_after_current_swap_alone(tmp_path, vendor_archive):
    swap = prepare_swap(vendor_archive, tmp_path / "swap")
    printer = AdoptPrinter()
    execute([], printer, swap_job=swap, wait_current=True, current_swap="none")
    assert printer.calls == ["finish", "idle", "upload", "idle", "start", "finish"]


@pytest.mark.parametrize("state", ["IDLE", "FINISH", "PAUSE", "FAILED"])
def test_cannot_arm_from_already_finished_or_failed_current_job(tmp_path, vendor_archive, state):
    swap = prepare_swap(vendor_archive, tmp_path / "swap")
    printer = AdoptPrinter(state)
    with pytest.raises(RuntimeError, match="no active"):
        execute([], printer, swap_job=swap, wait_current=True, current_swap="none")
    assert "start" not in printer.calls


def test_unknown_current_swap_setting_blocks_before_read(tmp_path, vendor_archive):
    swap = prepare_swap(vendor_archive, tmp_path / "swap")
    printer = AdoptPrinter()
    with pytest.raises(ValueError, match="declare"):
        execute([], printer, swap_job=swap, wait_current=True)
    assert not printer.adopted


@pytest.mark.parametrize("end", [{"gcode_state": "PAUSE"}, {"gcode_state": "FAILED"},
                                {"print_error": 99}, {"task_id": "replacement", "gcode_state": "FINISH"},
                                {"subtask_name": "other", "gcode_state": "FINISH"}])
def test_current_failure_or_replacement_suppresses_swap(tmp_path, vendor_archive, end):
    swap = prepare_swap(vendor_archive, tmp_path / "swap")
    printer = AdoptPrinter(end=end)
    with pytest.raises(RuntimeError):
        execute([], printer, swap_job=swap, wait_current=True, current_swap="none")
    assert "start" not in printer.calls


def test_stop_while_observing_current_prevents_swap(tmp_path, vendor_archive):
    swap = prepare_swap(vendor_archive, tmp_path / "swap")
    printer = AdoptPrinter()
    stop = Event()
    with pytest.raises(QueueStopped):
        execute([], printer, swap_job=swap, wait_current=True, current_swap="none", stop=stop,
                emit=lambda e: stop.set())
    assert "start" not in printer.calls


def test_stop_during_swap_allows_its_completion_but_no_next_print(tmp_path, vendor_archive):
    swap = prepare_swap(vendor_archive, tmp_path / "swap")
    printer = FakePrinter()
    stop = Event()
    original = printer.start_swap
    def start_swap(*args):
        original(*args)
        stop.set()
    printer.start_swap = start_swap
    with pytest.raises(QueueStopped):
        execute([job(tmp_path)] * 2, printer, swap_job=swap, stop=stop)
    assert printer.calls.count("start") == printer.calls.count("finish") == 2


def test_read_only_snapshot_never_uploads_or_starts():
    printer = AdoptPrinter()
    state = Monitor(printer).snapshot()
    assert state["gcode_state"] == "RUNNING"
    assert printer.calls == []


def test_late_job_identity_is_pinned():
    completion = Completion("current")
    completion.update({"subtask_name": "current", "gcode_state": "PREPARE", "task_id": "0"})
    completion.update({"task_id": "first", "gcode_state": "RUNNING"})
    with pytest.raises(RuntimeError, match="identity changed"):
        completion.update({"task_id": "second", "gcode_state": "FINISH"})


def test_status_cli_is_independent_of_inputs_and_slicing(monkeypatch, capsys):
    printer = AdoptPrinter()
    printer.connect = lambda: None
    printer.disconnect = lambda: None
    monkeypatch.setattr(orchestrator, "load", lambda p: object())
    monkeypatch.setattr(orchestrator, "prepare", lambda *a, **k: pytest.fail("sliced during status"))
    monkeypatch.setattr("a1print.mqtt.Printer", lambda c: printer)
    assert orchestrator.main(["--status"]) == 0
    assert '"event": "status"' in capsys.readouterr().out
    assert "start" not in printer.calls

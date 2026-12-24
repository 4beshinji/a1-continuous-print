from __future__ import annotations

from dataclasses import replace
import json

import pytest

from a1print import orchestrator
from a1print.monitor import Monitor, MonitoringError
from a1print.mqtt import Printer
from a1print.queue import run_queue
from a1print.slicer import prepare
from a1print.swap import prepare_swap
from test_queue import FakePrinter, archive
from test_transport import monitor_stub


@pytest.mark.parametrize("percent,level", [(50, "1"), (100, "2"), (124, "3"), (166, "4")])
def test_speed_uses_studio_mode_command(percent, level):
    sent = []
    printer = object.__new__(Printer)
    printer._send = sent.append
    printer.set_speed(percent)
    assert sent == [{"print": {"sequence_id": "0", "command": "print_speed", "param": level}}]


@pytest.mark.parametrize("percent", [True, 0, 1, 2, 49, 101, 125, 167, "50", 50.0, 166.0])
def test_invalid_speed_is_never_published(percent):
    printer = object.__new__(Printer)
    printer._send = lambda payload: pytest.fail("published invalid speed")
    with pytest.raises(ValueError):
        printer.set_speed(percent)


def test_speed_waits_for_matching_running_job_and_fresh_ack(monkeypatch):
    printer = monitor_stub(monkeypatch, [
        {"subtask_name": "old", "gcode_state": "FINISH", "spd_lvl": 1},
        {"subtask_name": "new", "gcode_state": "PREPARE", "spd_lvl": 1},
        {"gcode_state": "RUNNING", "spd_lvl": 2},
        {"spd_lvl": 1}, {"gcode_state": "FINISH", "spd_lvl": 2},
    ])
    Monitor(printer).wait("new", 1000, speed_percent=50)
    assert len(printer.sent) == 1
    assert printer.sent[0]["print"]["param"] == "1"


@pytest.mark.parametrize("percent,level", [(124, 3), (166, 4)])
def test_fast_mode_waits_for_first_layer_and_confirms_once(monkeypatch, percent, level):
    printer = monitor_stub(monkeypatch, [
        {"subtask_name": "new", "gcode_state": "PREPARE", "layer_num": 0},
        {"gcode_state": "RUNNING", "layer_num": 0, "spd_lvl": 2, "spd_mag": 100},
        {"layer_num": 1},
        {"spd_lvl": level, "spd_mag": percent},
        {"gcode_state": "FINISH", "spd_lvl": 2, "spd_mag": 100},
    ])
    observations, events = [], []
    Monitor(printer).wait("new", 1000, speed_percent=percent, wait_for_layer=True,
                         on_status=lambda state: observations.append((state, len(printer.sent))),
                         on_event=events.append)
    assert all(sent == 0 for state, sent in observations if state["layer_num"] == 0)
    assert printer.sent == [{"print": {"sequence_id": "0", "command": "print_speed",
                                       "param": str(level)}}]
    assert events == []


@pytest.mark.parametrize("reports,reason", [
    ([{"subtask_name": "other", "gcode_state": "RUNNING"}], "different"),
])
def test_wrong_job_blocks_speed_write(monkeypatch, reports, reason):
    printer = monitor_stub(monkeypatch, reports)
    with pytest.raises(RuntimeError, match=reason):
        Monitor(printer).wait("new", 1000, speed_percent=50)
    assert len(printer.sent) == (0 if reason == "different" else 1)


def test_speed_confirmation_timeout_does_not_resend(monkeypatch):
    printer = monitor_stub(monkeypatch, [
        {"subtask_name": "new", "gcode_state": "RUNNING", "spd_lvl": 2}
    ] * 100 + [{"gcode_state": "FINISH"}])
    events = []
    Monitor(printer).wait("new", 1000, speed_percent=50, on_event=events.append)
    assert [e["event"] for e in events] == ["speed_unconfirmed"]
    assert len(printer.sent) == 1


def test_silent_reset_in_official_end_waits_for_finish(monkeypatch):
    printer = monitor_stub(monkeypatch, [
        {"subtask_name": "new", "gcode_state": "RUNNING", "spd_lvl": 2},
        {"spd_lvl": 1},
        # Based on the first VHS_pod log: last layer, 99%, both heaters off.
        {"layer_num": 1100, "total_layer_num": 1100, "mc_percent": 99,
         "bed_target_temper": 0, "nozzle_target_temper": 0},
        {"spd_lvl": 2}, {"spd_lvl": 2},
        {"gcode_state": "FINISH", "mc_percent": 100},
    ])
    statuses = []
    Monitor(printer).wait("new", 1000, speed_percent=50, on_status=statuses.append)
    assert statuses[-1]["gcode_state"] == "FINISH"
    assert len(printer.sent) == 1  # Do not set Silent again during unloading/end.


def test_end_speed_reset_without_finish_never_completes(monkeypatch):
    reports = [
        {"subtask_name": "new", "gcode_state": "RUNNING"}, {"spd_lvl": 1},
        {"layer_num": 1100, "total_layer_num": 1100, "bed_target_temper": 0,
         "nozzle_target_temper": 0, "spd_lvl": 2},
    ] + [{"spd_lvl": 2}] * 100
    printer = monitor_stub(monkeypatch, reports)
    with pytest.raises(TimeoutError, match="completion not confirmed"):
        Monitor(printer).wait("new", 50, speed_percent=50)


@pytest.mark.parametrize("percent,level", [(50, 1), (100, 2)])
def test_transient_end_level_253_waits_for_real_finish(monkeypatch, percent, level):
    printer = monitor_stub(monkeypatch, [
        {"subtask_name": "new", "gcode_state": "RUNNING", "layer_num": 1},
        {"spd_lvl": level, "spd_mag": percent},
        {"layer_num": 179, "total_layer_num": 179, "mc_percent": 99,
         "bed_target_temper": 0, "nozzle_target_temper": 0, "spd_lvl": 253, "spd_mag": 100},
        {"gcode_state": "FINISH", "mc_percent": 100, "spd_lvl": 2},
    ])
    statuses = []
    Monitor(printer).wait("new", 1000, speed_percent=percent, wait_for_layer=True,
                         on_status=statuses.append)
    assert statuses[-2]["gcode_state"] == "RUNNING"
    assert statuses[-1]["gcode_state"] == "FINISH"
    assert len(printer.sent) == 1


@pytest.mark.parametrize("end", [
    {"layer_num": 178}, {"total_layer_num": 0},
    {"bed_target_temper": 70}, {"nozzle_target_temper": 230},
    {"spd_mag": 50}, {"spd_mag": None}, {"spd_lvl": 3},
])
def test_any_speed_change_does_not_gate_completion(monkeypatch, end):
    printer = monitor_stub(monkeypatch, [
        {"subtask_name": "new", "gcode_state": "RUNNING", "layer_num": 1},
        {"spd_lvl": 2, "spd_mag": 100},
        {"layer_num": 179, "total_layer_num": 179, "bed_target_temper": 0,
         "nozzle_target_temper": 0, "spd_lvl": 253, "spd_mag": 100, **end},
        {"gcode_state": "FINISH"},
    ])
    Monitor(printer).wait("new", 1000, speed_percent=100, wait_for_layer=True)
    assert len(printer.sent) == 1


def test_transient_level_without_finish_never_completes(monkeypatch):
    printer = monitor_stub(monkeypatch, [
        {"subtask_name": "new", "gcode_state": "RUNNING", "layer_num": 1},
        {"spd_lvl": 2, "spd_mag": 100},
    ] + [{"layer_num": 179, "total_layer_num": 179, "bed_target_temper": 0,
          "nozzle_target_temper": 0, "spd_lvl": 253, "spd_mag": 100}] * 100)
    with pytest.raises(TimeoutError, match="completion not confirmed"):
        Monitor(printer).wait("new", 50, speed_percent=100, wait_for_layer=True)


@pytest.mark.parametrize("end_state", [
    {"layer_num": 1099, "total_layer_num": 1100, "bed_target_temper": 0, "nozzle_target_temper": 0},
    {"layer_num": 1100, "total_layer_num": 1100, "bed_target_temper": 70, "nozzle_target_temper": 0},
    {"layer_num": 1100, "total_layer_num": 1100, "bed_target_temper": 0, "nozzle_target_temper": 245},
    {"bed_target_temper": 0, "nozzle_target_temper": 0},
    {"layer_num": 0, "total_layer_num": 0, "bed_target_temper": 0, "nozzle_target_temper": 0},
    {"layer_num": 1100, "total_layer_num": 1100, "bed_target_temper": 0,
     "nozzle_target_temper": 0, "spd_lvl": 3},
])
def test_silent_speed_change_does_not_gate_completion(monkeypatch, end_state):
    printer = monitor_stub(monkeypatch, [
        {"subtask_name": "new", "gcode_state": "RUNNING"}, {"spd_lvl": 1},
        {"spd_lvl": 2, **end_state},
        {"gcode_state": "FINISH"},
    ])
    Monitor(printer).wait("new", 1000, speed_percent=50)
    assert len(printer.sent) == 1


def test_monitoring_diagnostic_does_not_expose_raw_identity():
    error = MonitoringError("printer job identity changed", {
        "gcode_state": "FINISH", "spd_lvl": 2, "task_id": "private-task",
        "gcode_file": "private-file", "serial": "private-serial", "access_code": "private-code",
    })
    assert error.status == {"gcode_state": "FINISH", "spd_lvl": 2}


def test_network_phase_reports_safe_monitor_reason(tmp_path, monkeypatch, capsys, vendor_archive):
    source = archive(tmp_path / "print.3mf")
    printer = FakePrinter()
    printer.connect = lambda: None
    printer.disconnect = lambda: None
    monkeypatch.setattr(orchestrator, "load", lambda *a: object())
    monkeypatch.setattr("a1print.mqtt.Printer", lambda config: printer)

    def fail(*args, **kwargs):
        raise MonitoringError("printer reported a print error", {
            "gcode_state": "RUNNING", "spd_lvl": 2, "access_code": "private-code"})

    monkeypatch.setattr(orchestrator, "run_queue", fail)
    assert orchestrator.main([str(source), "--start", "--output-dir", str(tmp_path / "out")]) == 1
    record = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert record == {"event": "error", "reason": "printer reported a print error",
                      "status": {"gcode_state": "RUNNING", "spd_lvl": 2}}


def test_end_reset_then_swap_and_next_print(tmp_path, vendor_archive):
    class EndResetPrinter(SpeedPrinter):
        def start(self, remote, plate):
            super().start(remote, plate)
            self.reports.insert(1, {"layer_num": 1100, "total_layer_num": 1100,
                                   "mc_percent": 99, "bed_target_temper": 0,
                                   "nozzle_target_temper": 0, "spd_lvl": 2})

    source = archive(tmp_path / "print.3mf")
    job = prepare([source], tmp_path / "out", executable="unused")[0]
    swap = prepare_swap(vendor_archive, tmp_path / "swap")
    printer = EndResetPrinter()
    events = []
    run_queue([replace(job, speed_percent=50), replace(job, speed_percent=100)],
              printer, "test", timeout=10, between_seconds=0,
              swap_job=swap, emit=events.append)
    assert [e["event"] for e in events if e["event"] != "status"] == [
        "starting", "finished", "swap_starting", "swap_finished", "starting", "finished"]


class SpeedPrinter(FakePrinter):
    def start(self, remote, plate):
        super().start(remote, plate)
        self.reports[0]["layer_num"] = 1

    def set_speed(self, percent):
        self.calls.append(("speed", percent))
        self.reports.insert(0, {"spd_lvl": 1 if percent == 50 else 2, "spd_mag": percent})


def test_speed_applies_after_startup_reset_and_confirms_actual_magnitude(monkeypatch):
    printer = monitor_stub(monkeypatch, [
        {"subtask_name": "new", "gcode_state": "RUNNING", "layer_num": 0,
         "spd_lvl": 1, "spd_mag": 100},  # startup may reset M220 even with Silent selected
        {"spd_mag": 100},
        {"layer_num": 1},
        {"spd_lvl": 1},  # mode alone is not proof of actual 50% feedrate
        {"spd_mag": 50},
        {"layer_num": 1100, "total_layer_num": 1100, "bed_target_temper": 0,
         "nozzle_target_temper": 0, "spd_mag": 100},  # M220 S100 precedes the mode reset
        {"spd_lvl": 2}, {"gcode_state": "FINISH"},
    ])
    observations = []
    Monitor(printer).wait("new", 1000, speed_percent=50, wait_for_layer=True,
                         on_status=lambda state: observations.append((state.copy(), len(printer.sent))))
    assert all(sent == 0 for state, sent in observations if state.get("layer_num") == 0)
    assert observations[-1][0]["gcode_state"] == "FINISH"
    assert len(printer.sent) == 1


def test_speed_mode_without_actual_magnitude_warns_and_continues(monkeypatch):
    printer = monitor_stub(monkeypatch, [
        {"subtask_name": "new", "gcode_state": "RUNNING", "layer_num": 1,
         "spd_lvl": 1, "spd_mag": 100}
    ] * 100 + [{"gcode_state": "FINISH"}])
    events = []
    Monitor(printer).wait("new", 1000, speed_percent=50, wait_for_layer=True, on_event=events.append)
    assert [e["event"] for e in events] == ["speed_unconfirmed"]
    assert len(printer.sent) == 1


def test_print_swap_print_applies_silent_then_standard(tmp_path, vendor_archive):
    source = archive(tmp_path / "print.3mf")
    job = prepare([source], tmp_path / "out", executable="unused")[0]
    swap = prepare_swap(vendor_archive, tmp_path / "swap")
    jobs = [replace(job, speed_percent=50), replace(job, speed_percent=100)]
    printer = SpeedPrinter()
    run_queue(jobs, printer, "test", timeout=10, between_seconds=0,
              swap_job=swap, emit=lambda e: None)
    assert [call for call in printer.calls if isinstance(call, tuple)] == [
        ("speed", 50), ("speed", 100), ("speed", 100)]
    assert printer.calls.count("finish") == 3


@pytest.mark.parametrize("send_fails", [False, True])
def test_unconfirmed_speed_allows_swap_and_next_print(tmp_path, vendor_archive, send_fails):
    source = archive(tmp_path / "print.3mf")
    job = replace(prepare([source], tmp_path / "out", executable="unused")[0], speed_percent=50)
    swap = prepare_swap(vendor_archive, tmp_path / "swap")
    printer = SpeedPrinter()
    def set_speed(percent):
        if send_fails:
            raise ConnectionError("speed publish failed")
    printer.set_speed = set_speed
    events = []
    run_queue([job, job], printer, "test", timeout=10, between_seconds=0,
              swap_job=swap, emit=events.append)
    assert printer.calls.count("start") == printer.calls.count("finish") == 3
    assert [e["event"] for e in events].count("speed_request_failed" if send_fails else "speed_unconfirmed") == 3


def test_silent_file_preview_selects_only_requested_inputs(tmp_path, monkeypatch, capsys, vendor_archive):
    first = archive(tmp_path / "one.3mf")
    second = archive(tmp_path / "two.3mf")
    original = first.read_bytes()
    monkeypatch.setattr(orchestrator, "load", lambda *a: pytest.fail("preview read credentials"))
    monkeypatch.setattr(Printer, "connect", lambda *a: pytest.fail("preview connected"))
    assert orchestrator.main([str(first), str(second), "--silent-file", str(first),
                              "--output-dir", str(tmp_path / "out")]) == 0
    jobs = json.loads(capsys.readouterr().out)["jobs"]
    assert [j["speed_percent"] for j in jobs] == [50, 100]
    assert first.read_bytes() == original


def test_unmatched_silent_file_stops_before_preparation(tmp_path, monkeypatch, capsys):
    source = archive(tmp_path / "one.3mf")
    monkeypatch.setattr(orchestrator, "prepare", lambda *a, **k: pytest.fail("prepared unmatched input"))
    assert orchestrator.main([str(source), "--silent-file", str(tmp_path / "typo.3mf")]) == 1
    assert "queue inputs" in capsys.readouterr().out

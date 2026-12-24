from __future__ import annotations

import io
import queue
import threading
from pathlib import Path

import pytest

from a1print import monitor, mqtt
from a1print.config import PrinterConfig, load
from a1print.ftps import ImplicitFTP_TLS
from a1print.mqtt import Printer
from a1print.monitor import Completion, Monitor, MonitoringError


def monitor_stub(monkeypatch, reports):
    """Exercise the real monitor loop with deterministic time and no sockets."""
    printer = object.__new__(Printer)
    printer.sent = []
    printer._drain = lambda: None
    printer._send = printer.sent.append
    printer._pushall = lambda: None
    printer.reconnect_for_monitoring = None
    clock = iter(range(10000))
    monkeypatch.setattr(monitor.time, "monotonic", lambda: next(clock))
    source = iter(reports)
    printer._read = lambda: next(source, {})
    return printer


def test_monitor_waits_for_its_active_job_and_finish(monkeypatch):
    printer = monitor_stub(monkeypatch, [
        {"subtask_name": "old", "gcode_state": "FINISH"},
        {"subtask_name": "new", "gcode_state": "PREPARE"},
        {"gcode_state": "RUNNING"}, {"gcode_state": "FINISH"},
    ])
    printer.start("new.gcode.3mf", "Metadata/plate_1.gcode")
    Monitor(printer).wait("new", 1000)
    assert len(printer.sent) == 1


def test_no_start_confirmation_times_out_without_resending(monkeypatch):
    # Regular unrelated telemetry must not mask an unconfirmed start.
    printer = monitor_stub(monkeypatch, [{"mc_percent": 100}] * 500)
    with pytest.raises(TimeoutError, match="start not confirmed"):
        printer.start("new.gcode.3mf", "Metadata/plate_1.gcode")
        Monitor(printer).wait("new", 1000)
    assert len(printer.sent) == 1


def test_lost_telemetry_times_out_after_active(monkeypatch):
    printer = monitor_stub(monkeypatch, [{"subtask_name": "new", "gcode_state": "RUNNING"}])
    with pytest.raises(TimeoutError, match="telemetry lost"):
        printer.start("new.gcode.3mf", "Metadata/plate_1.gcode")
        Monitor(printer).wait("new", 1000)


def test_per_print_timeout_with_live_telemetry(monkeypatch):
    printer = monitor_stub(monkeypatch, [{"subtask_name": "new", "gcode_state": "RUNNING"}] * 100)
    with pytest.raises(TimeoutError, match="completion not confirmed"):
        printer.start("new.gcode.3mf", "Metadata/plate_1.gcode")
        Monitor(printer).wait("new", 15)


def test_idle_check_rejects_a_busy_printer(monkeypatch):
    printer = monitor_stub(monkeypatch, [{"gcode_state": "RUNNING", "subtask_name": "busy"}])
    with pytest.raises(RuntimeError, match="not idle"):
        printer.ensure_idle()


def test_disconnect_is_detected_without_waiting():
    printer = object.__new__(Printer)
    printer.lost = threading.Event()
    printer.lost.set()
    printer.reports = queue.Queue()
    with pytest.raises(ConnectionError):
        printer._read()


def test_upload_size_mismatch_prevents_start(tmp_path: Path, monkeypatch):
    path = tmp_path / "job.3mf"
    path.write_bytes(b"data")
    printer = object.__new__(Printer)
    printer.config = PrinterConfig("dummy-host", "dummy-serial", "dummy-code")
    monkeypatch.setattr(mqtt, "upload", lambda *a: ("job.3mf", 2))
    with pytest.raises(IOError, match="size does not match"):
        printer.upload(path, "job.3mf")


def test_ftps_upload_closes_data_connection_without_unwrap():
    calls = []
    class DataConnection:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            calls.append("closed")
        def sendall(self, block):
            calls.append(block)
        def unwrap(self):
            pytest.fail("Bambu STOR hangs if TLS unwrap is attempted")
    ftp = object.__new__(ImplicitFTP_TLS)
    ftp.voidcmd = calls.append
    ftp.transfercmd = lambda *a: DataConnection()
    ftp.voidresp = lambda: "226 OK"
    assert ftp.storbinary("STOR /job.3mf", io.BytesIO(b"abcd"), blocksize=2) == "226 OK"
    assert calls == ["TYPE I", b"ab", b"cd", "closed"]


def test_config_env_overrides_and_secret_is_not_in_repr(tmp_path: Path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('[printer]\nhost="dummy"\nserial="dummy"\naccess_code="dummy"\n')
    monkeypatch.setenv("A1_HOST", "override")
    monkeypatch.setenv("A1_ACCESS_CODE", "not-a-real-access-code")
    config = load(path)
    assert config.host == "override" and config.access_code == "not-a-real-access-code"
    assert "not-a-real-access-code" not in repr(config)


def test_monitor_reconnects_after_disconnect_without_replaying_start(monkeypatch):
    printer = monitor_stub(monkeypatch, [])
    source = iter([
        {"subtask_name": "new", "gcode_state": "RUNNING", "gcode_file": "new.gcode.3mf"},
        ConnectionError("disconnected"),
        {"msg": 0, "subtask_name": "new", "gcode_state": "FINISH", "gcode_file": ""},
    ])
    def read():
        report = next(source, {})
        if isinstance(report, Exception):
            raise report
        return report
    printer._read = read
    reconnects = []
    printer.reconnect_for_monitoring = lambda: reconnects.append(True)
    events = []
    printer.start("new.gcode.3mf", "Metadata/plate_1.gcode")
    Monitor(printer).wait("new", 1000, on_event=events.append)
    assert len(printer.sent) == len(reconnects) == 1
    assert [e["event"] for e in events] == ["monitor_reconnecting", "monitor_reconnected"]


def test_reconnected_replacement_job_is_rejected(monkeypatch):
    printer = monitor_stub(monkeypatch, [])
    source = iter([
        {"subtask_name": "new", "gcode_state": "RUNNING", "task_id": "original"},
        ConnectionError("disconnected"),
        {"msg": 0, "subtask_name": "new", "gcode_state": "FINISH", "task_id": "replacement"},
    ])
    def read():
        report = next(source, {})
        if isinstance(report, Exception):
            raise report
        return report
    printer._read = read
    printer.reconnect_for_monitoring = lambda: None
    with pytest.raises(MonitoringError, match="identity changed"):
        Monitor(printer).wait("new", 1000)
    assert printer.sent == []


def test_reconnection_is_bounded_and_never_replays_start(monkeypatch):
    printer = monitor_stub(monkeypatch, [])
    def disconnected():
        raise ConnectionError("private connection details")
    printer._read = disconnected
    attempts = []
    def reconnect():
        attempts.append(True)
        raise ConnectionError("private connection details")
    printer.reconnect_for_monitoring = reconnect
    monkeypatch.setattr(monitor.time, "sleep", lambda _: None)
    printer.start("new.gcode.3mf", "Metadata/plate_1.gcode")
    with pytest.raises(MonitoringError, match="reconnection failed") as error:
        Monitor(printer).wait("new", 1000)
    assert len(attempts) == 3 and len(printer.sent) == 1
    assert "private" not in str(error.value)


def test_monitor_recovers_silent_telemetry_loss(monkeypatch):
    printer = monitor_stub(monkeypatch, [
        {"subtask_name": "new", "gcode_state": "RUNNING", "task_id": "original"},
    ])
    reconnects = []
    def reconnect():
        reconnects.append(True)
        printer._read = lambda: {"msg": 0, "subtask_name": "new", "gcode_state": "FINISH",
                                 "task_id": "original"}
    printer.reconnect_for_monitoring = reconnect
    Monitor(printer).wait("new", 1000)
    assert reconnects == [True] and printer.sent == []


def test_reconnection_requires_full_snapshot(monkeypatch):
    printer = monitor_stub(monkeypatch, [
        {"gcode_state": "FINISH", "subtask_name": "stale", "msg": 1},
        {"gcode_state": "RUNNING", "subtask_name": "actual", "msg": 0},
    ])
    assert Monitor(printer).snapshot(require_full=True)["subtask_name"] == "actual"


def test_transport_reconnect_clears_old_connection_state():
    printer = object.__new__(Printer)
    printer.config = PrinterConfig("dummy-host", "dummy-serial", "dummy-code")
    printer.ready = threading.Event()
    printer.lost = threading.Event()
    printer.ready.set()
    printer.lost.set()
    printer.reports = queue.Queue()
    printer.reports.put({"gcode_state": "FINISH"})
    calls = []
    class Client:
        def disconnect(self):
            calls.append("disconnect")
        def loop_stop(self):
            calls.append("stop")
        def connect(self, *args, **kwargs):
            assert not printer.ready.is_set() and not printer.lost.is_set()
            calls.append("connect")
        def loop_start(self):
            calls.append("start_loop")
            printer.ready.set()
    printer.client = Client()
    printer.reconnect_for_monitoring()
    assert calls == ["disconnect", "stop", "connect", "start_loop"]
    assert printer.reports.empty()


def test_finish_may_clear_gcode_file_after_observed_activity():
    completion = Completion("new")
    completion.update({"subtask_name": "new", "gcode_state": "RUNNING",
                       "gcode_file": "new.gcode.3mf", "task_id": "original"})
    assert completion.update({"gcode_state": "FINISH", "gcode_file": ""})


@pytest.mark.parametrize("end", [
    {"gcode_state": "RUNNING", "gcode_file": ""},
    {"gcode_state": "FINISH", "gcode_file": "replacement.gcode.3mf"},
    {"gcode_state": "FINISH", "gcode_file": "", "task_id": "replacement"},
    {"gcode_state": "FINISH", "gcode_file": "", "subtask_name": "other"},
])
def test_finish_cleanup_does_not_hide_job_changes(end):
    completion = Completion("new")
    completion.update({"subtask_name": "new", "gcode_state": "RUNNING",
                       "gcode_file": "new.gcode.3mf", "task_id": "original"})
    with pytest.raises(MonitoringError):
        completion.update(end)

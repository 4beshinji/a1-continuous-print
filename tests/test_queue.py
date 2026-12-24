from __future__ import annotations

import json
import re
import subprocess
import zipfile
from pathlib import Path

import pytest

from a1print import orchestrator, slicer
from a1print.monitor import Completion
from a1print.mqtt import Printer, build_start_payload
from a1print.queue import run_queue
from a1print.slicer import Job, collect_inputs, prepare
from test_verify import gcode as embedded_gcode
from a1print.swap import prepare_swap


@pytest.fixture(autouse=True)
def vendor_file(vendor_archive):
    return vendor_archive


def gcode():
    return re.sub(r"; \[tl-swap-injected\] BEGIN.*?; \[tl-swap-injected\] END\n", "", embedded_gcode(), flags=re.S)


def archive(path: Path, plates=(1,), *, valid=True, usage="20") -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for number in plates:
            text = gcode() if valid else "not printable"
            text += f"; filament used [mm] = {usage}\n"
            zf.writestr(f"Metadata/plate_{number}.gcode", text)
    return path


def test_directory_snapshot_and_argument_order(tmp_path: Path):
    a = tmp_path / "02.stl"
    b = tmp_path / "01.3MF"
    a.touch()
    b.touch()
    (tmp_path / "notes.txt").touch()
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "03.stl").touch()
    assert collect_inputs([], tmp_path) == [b, a]
    assert collect_inputs([a, b, a], None) == [a, b, a]


@pytest.mark.parametrize("files,directory", [([], None), ([Path("a.stl")], Path("inbox"))])
def test_ambiguous_inputs_fail(files, directory):
    with pytest.raises(ValueError, match="files OR"):
        collect_inputs(files, directory)


def test_empty_folder_and_bad_extension_fail(tmp_path: Path):
    with pytest.raises(ValueError, match="no .stl"):
        collect_inputs([], tmp_path)
    wrong = tmp_path / "model.step"
    wrong.touch()
    with pytest.raises(ValueError, match="existing .stl"):
        collect_inputs([wrong], None)


def test_sliced_archive_is_copied_and_all_plates_sorted(tmp_path: Path):
    source = archive(tmp_path / "export.3mf", (2, 1))
    original = source.read_bytes()
    jobs = prepare([source], tmp_path / "out", executable="must-not-run")
    assert [j.plate for j in jobs] == ["Metadata/plate_1.gcode", "Metadata/plate_2.gcode"]
    assert jobs[0].archive != source
    assert jobs[0].archive.read_bytes() == original == source.read_bytes()
    source.write_bytes(b"changed after preparation")
    assert jobs[0].archive.read_bytes() == original


def test_stl_requires_profiles_before_creating_output(tmp_path: Path):
    source = tmp_path / "model.stl"
    source.touch()
    with pytest.raises(ValueError, match="STL requires"):
        prepare([source], tmp_path / "out", executable="unused")
    assert not (tmp_path / "out").exists()


def test_stl_is_sliced_with_explicit_profiles_and_no_gcode_edit(tmp_path: Path, monkeypatch):
    source = tmp_path / "part with spaces.stl"
    source.write_text("solid part\nendsolid part\n")
    profiles = [tmp_path / f"{name}.json" for name in ("machine", "process", "filament")]
    for profile in profiles:
        profile.write_text("{}")
    commands = []

    def fake_slice(command, **kwargs):
        commands.append(command)
        folder = Path(command[command.index("--outputdir") + 1])
        assert Path(command[-1]).read_bytes() == source.read_bytes()
        assert kwargs["check"] and kwargs["timeout"] == 1800
        archive(folder / command[command.index("--export-3mf") + 1])

    monkeypatch.setattr(slicer.subprocess, "run", fake_slice)
    jobs = prepare([source], tmp_path / "out", executable="studio", machine=profiles[0],
                   process=profiles[1], filament=profiles[2])
    command = commands[0]
    assert command[0] == "studio" and "--orient" not in command
    assert command[command.index("--load-settings") + 1] == f"{profiles[0]};{profiles[1]}"
    assert len(jobs) == 1
    with zipfile.ZipFile(jobs[0].archive) as zf:
        assert zf.read(jobs[0].plate).decode() == gcode() + "; filament used [mm] = 20\n"


def test_slicer_failure_stops_preparation(tmp_path: Path, monkeypatch):
    source = tmp_path / "project.3mf"
    with zipfile.ZipFile(source, "w") as zf:
        zf.writestr("3D/3dmodel.model", "model")
    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "studio")
    monkeypatch.setattr(slicer.subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        prepare([source], tmp_path / "out", executable="studio")


@pytest.mark.parametrize("usage", ["10,20", "10,0", "nan", "0", "-1"])
def test_unsupported_filament_usage_is_rejected(tmp_path: Path, usage):
    source = archive(tmp_path / "model.gcode.3mf", usage=usage)
    with pytest.raises(ValueError):
        prepare([source], tmp_path / "out", executable="unused")


def test_preview_is_offline_and_returns_json(tmp_path: Path, monkeypatch, capsys):
    source = archive(tmp_path / "one.gcode.3mf")
    monkeypatch.setattr(orchestrator, "load", lambda *a: pytest.fail("preview read credentials"))
    monkeypatch.setattr(Printer, "connect", lambda *a: pytest.fail("preview connected"))
    assert orchestrator.main([str(source), "--output-dir", str(tmp_path / "out")]) == 0
    assert json.loads(capsys.readouterr().out)["event"] == "prepared"


def test_bad_second_input_prevents_any_printer_connection(tmp_path: Path, monkeypatch, capsys):
    first = archive(tmp_path / "first.gcode.3mf")
    second = archive(tmp_path / "second.gcode.3mf", valid=False)
    monkeypatch.setattr(orchestrator, "load", lambda *a: object())
    monkeypatch.setattr(Printer, "connect", lambda *a: pytest.fail("started before full validation"))
    assert orchestrator.main([str(first), str(second), "--start", "--output-dir",
                              str(tmp_path / "out")]) == 1
    assert json.loads(capsys.readouterr().out)["event"] == "error"


class FakePrinter:
    def __init__(self, fail_at=None):
        self.calls = []
        self.fail_at = fail_at

    def ensure_idle(self):
        self.calls.append("idle")

    def upload(self, path, remote):
        self.calls.append("upload")

    def reset_reports(self):
        self.reports = []

    def request_status(self):
        if not getattr(self, "reports", None):
            self.reports = [{"gcode_state": "IDLE"}]

    def read_report(self):
        if self.fail_at == self.calls.count("start"):
            raise TimeoutError("ambiguous print completion")
        report = self.reports.pop(0) if self.reports else {}
        if report.get("gcode_state") == "FINISH":
            self.calls.append("finish")
        return report

    def start(self, remote, plate):
        self.calls.append("start")
        self.reports = [
            {"subtask_name": remote.removesuffix(".gcode.3mf"), "gcode_state": "RUNNING"},
            {"gcode_state": "FINISH"},
        ]

    def start_swap(self, remote, plate):
        self.start(remote, plate)


def test_queue_waits_for_finish_before_next_upload(tmp_path: Path, monkeypatch, vendor_archive):
    printer = FakePrinter()
    sleeps = []
    monkeypatch.setattr("a1print.queue.time.sleep", sleeps.append)
    events = []
    jobs = [Job(tmp_path / "a.stl", tmp_path / "a.3mf", "Metadata/plate_1.gcode")] * 2
    run_queue(jobs, printer, "run", timeout=10, between_seconds=5, emit=events.append,
              swap_job=prepare_swap(vendor_archive, tmp_path / "swap"))
    assert printer.calls == ["idle", "upload", "idle", "start", "finish"] * 3
    assert sleeps == [5]
    assert [e["event"] for e in events if e["event"] != "status"] == [
        "starting", "finished", "swap_starting", "swap_finished", "starting", "finished"]


def test_queue_failure_never_starts_next_job(tmp_path: Path, vendor_archive):
    printer = FakePrinter(fail_at=1)
    jobs = [Job(tmp_path / "a", tmp_path / "a.3mf", "Metadata/plate_1.gcode")] * 2
    with pytest.raises(TimeoutError):
        run_queue(jobs, printer, "run", timeout=10, between_seconds=5, emit=lambda e: None,
                  swap_job=prepare_swap(vendor_archive, tmp_path / "swap"))
    assert printer.calls == ["idle", "upload", "idle", "start"]


def test_stale_finish_and_matching_finish_before_active_do_not_complete():
    completion = Completion("new")
    assert not completion.update({"subtask_name": "old", "gcode_state": "FINISH"})
    assert not completion.update({"subtask_name": "new", "gcode_state": "FINISH"})
    assert not completion.update({"gcode_state": "PREPARE"})
    assert completion.update({"gcode_state": "FINISH"})


@pytest.mark.parametrize("report", [
    {"subtask_name": "new", "gcode_state": "PAUSE"},
    {"subtask_name": "new", "gcode_state": "FAILED"},
    {"subtask_name": "other", "gcode_state": "RUNNING"},
    {"print_error": 42},
])
def test_failure_pause_error_or_wrong_job_stops(report):
    with pytest.raises(RuntimeError):
        Completion("new").update(report)


def test_idle_after_start_is_not_completion():
    completion = Completion("new")
    completion.update({"subtask_name": "new", "gcode_state": "RUNNING"})
    with pytest.raises(RuntimeError, match="without confirmed completion"):
        completion.update({"gcode_state": "IDLE"})


def test_start_cli_runs_the_prepared_queue(tmp_path: Path, monkeypatch, capsys):
    first = archive(tmp_path / "first.gcode.3mf")
    second = archive(tmp_path / "second.gcode.3mf")
    printer = FakePrinter()
    printer.connect = lambda: printer.calls.append("connect")
    printer.disconnect = lambda: printer.calls.append("disconnect")
    monkeypatch.setattr(orchestrator, "load", lambda *a: object())
    monkeypatch.setattr("a1print.mqtt.Printer", lambda config: printer)
    monkeypatch.setattr("a1print.queue.time.sleep", lambda seconds: None)
    assert orchestrator.main([str(first), str(second), "--start", "--output-dir",
                              str(tmp_path / "out")]) == 0
    assert printer.calls == ["connect"] + ["idle", "upload", "idle", "start", "finish"] * 3 + ["disconnect"]
    events = [json.loads(line)["event"] for line in capsys.readouterr().out.splitlines()]
    assert [e for e in events if e != "status"] == ["prepared", "starting", "finished",
        "swap_starting", "swap_finished", "starting", "finished"]


def test_start_payload_targets_plate_and_external_spool():
    payload = build_start_payload("a1q_run_0001.gcode.3mf", "Metadata/plate_2.gcode")["print"]
    assert payload["subtask_name"] == "a1q_run_0001"
    assert payload["param"] == "Metadata/plate_2.gcode"
    assert payload["url"] == "file:///sdcard/a1q_run_0001.gcode.3mf"
    assert payload["use_ams"] is False


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_invalid_timeout_rejected(value):
    with pytest.raises(SystemExit):
        orchestrator.main(["--timeout", value])

from __future__ import annotations

from email.message import Message
import io
import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from a1print import gui
from a1print.monitor import QueueStopped
from a1print.queue import run_queue
from a1print.slicer import Job
from test_queue import archive, FakePrinter


@pytest.fixture(autouse=True)
def vendor_file(vendor_archive):
    return vendor_archive


def reservations(tmp_path: Path) -> gui.Reservations:
    return gui.Reservations(gui.Options(output=tmp_path / "gui", between_seconds=0))


def add_file(queue: gui.Reservations, name: str, *, valid=True, plates=(1,)) -> Path:
    folder = queue.root / "inputs" / name.replace(".", "_")
    folder.mkdir(parents=True)
    source = archive(folder / name, plates, valid=valid)
    queue.add(source)
    return source


def wait(queue: gui.Reservations) -> None:
    queue.worker.join(3)
    assert not queue.worker.is_alive()


def test_reservations_order_copies_and_preparation_are_offline(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    first = add_file(queue, "first.3mf", plates=(2, 1))
    add_file(queue, "second.3mf")
    entries = queue.snapshot()["entries"]
    queue.edit([{**entries[1], "copies": 2}, entries[0]])
    monkeypatch.setattr(gui, "load", lambda *args: pytest.fail("credentials read during preparation"))
    monkeypatch.setattr("a1print.mqtt.Printer", lambda *args: pytest.fail("printer used in preview"))
    queue.prepare()
    wait(queue)
    snapshot = queue.snapshot()
    assert snapshot["phase"] == "ready"
    assert [j["name"] for j in snapshot["jobs"]] == ["second.3mf"] * 2 + ["first.3mf"] * 2
    assert [j["plate"] for j in snapshot["jobs"]][-2:] == [
        "Metadata/plate_1.gcode", "Metadata/plate_2.gcode"]
    original = queue.jobs[-1].archive.read_bytes()
    first.write_bytes(b"modified after validation")
    assert queue.jobs[-1].archive.read_bytes() == original


def test_restart_restores_reservations_without_start_or_ready_state(tmp_path):
    queue = reservations(tmp_path)
    add_file(queue, "first.3mf")
    queue.edit([{**queue.snapshot()["entries"][0], "copies": 3}])
    queue.prepare()
    wait(queue)
    restored = reservations(tmp_path)
    assert restored.snapshot()["entries"] == queue.snapshot()["entries"]
    assert restored.phase == "draft" and not restored.jobs and restored.worker is None
    with pytest.raises(ValueError, match="全プレート"):
        restored.start(True)


def test_restart_reuses_validated_swap_without_creating_duplicate_archives(tmp_path):
    queue = reservations(tmp_path)
    original = queue.swap_job.archive
    before = original.read_bytes()
    restored = reservations(tmp_path)
    assert restored.swap_job.archive == original
    assert list((queue.root / "swap").rglob('*.3mf')) == [original]
    assert original.read_bytes() == before
    original.write_bytes(b'changed')
    with pytest.raises(ValueError, match='changed'):
        reservations(tmp_path)


def test_edit_invalidates_prepared_data(tmp_path):
    queue = reservations(tmp_path)
    add_file(queue, "first.3mf")
    queue.prepare()
    wait(queue)
    queue.edit([{**queue.snapshot()["entries"][0], "copies": 2}])
    assert queue.phase == "draft" and not queue.jobs
    with pytest.raises(ValueError):
        queue.start(True)


def test_failed_save_keeps_visible_and_prepared_queue_consistent(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    add_file(queue, "first.3mf")
    queue.prepare()
    wait(queue)
    before = queue.snapshot()

    def fail(entries):
        raise OSError("disk full")

    monkeypatch.setattr(queue, "_save", fail)
    with pytest.raises(OSError):
        queue.edit([])
    assert queue.snapshot() == before
    assert reservations(tmp_path).snapshot()["entries"] == before["entries"]


def test_bad_second_input_cannot_be_started(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    add_file(queue, "first.3mf")
    add_file(queue, "second.3mf", valid=False)
    monkeypatch.setattr(gui, "load", lambda *args: pytest.fail("read credentials"))
    queue.prepare()
    wait(queue)
    assert queue.phase == "error" and not queue.jobs
    with pytest.raises(ValueError):
        queue.start(True)


@pytest.mark.parametrize("copies", [0, 101, True, 1.5, "2"])
def test_bad_copy_count_does_not_change_saved_queue(tmp_path, copies):
    queue = reservations(tmp_path)
    add_file(queue, "first.3mf")
    before = queue.snapshot()["entries"]
    with pytest.raises(ValueError):
        queue.edit([{**before[0], "copies": copies}])
    assert reservations(tmp_path).snapshot()["entries"] == before


def test_start_requires_confirmation_and_prevents_double_start(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    add_file(queue, "first.3mf")
    queue.prepare()
    wait(queue)
    with pytest.raises(ValueError, match="空プレート"):
        queue.start(False)
    monkeypatch.setattr(queue, "_launch", lambda target: None)
    queue.start(True)
    with pytest.raises(ValueError):
        queue.start(True)
    with pytest.raises(ValueError, match="処理中"):
        queue.edit([])


def printer_stub(monkeypatch, *, fail_at=None):
    printer = FakePrinter(fail_at=fail_at)
    printer.connect = lambda: printer.calls.append("connect")
    printer.disconnect = lambda: printer.calls.append("disconnect")
    monkeypatch.setattr(gui, "load", lambda *args: object())
    monkeypatch.setattr("a1print.mqtt.Printer", lambda *args: printer)
    return printer


def test_gui_prints_prepared_jobs_and_never_advances_on_failure(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    add_file(queue, "first.3mf")
    add_file(queue, "second.3mf")
    queue.prepare()
    wait(queue)
    printer = printer_stub(monkeypatch, fail_at=1)
    queue.start(True)
    wait(queue)
    assert queue.phase == "error"
    assert queue.job_states == ["error", "waiting"]
    assert printer.calls.count("start") == 1 and printer.calls[-1] == "disconnect"
    with pytest.raises(ValueError):
        queue.start(True)


def test_gui_success_tracks_all_finished_jobs(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    add_file(queue, "first.3mf", plates=(2, 1))
    queue.prepare()
    wait(queue)
    printer = printer_stub(monkeypatch)
    queue.start(True)
    wait(queue)
    assert queue.phase == "done" and queue.job_states == ["finished", "finished"]
    assert printer.calls == ["connect"] + ["idle", "upload", "idle", "start", "finish"] * 3 + ["disconnect"]


def test_stop_finishes_current_print_and_leaves_next_waiting(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    add_file(queue, "first.3mf")
    add_file(queue, "second.3mf")
    queue.prepare()
    wait(queue)
    printer = printer_stub(monkeypatch)
    original = printer.start

    def stop_during_print(*args):
        queue.request_stop()
        original(*args)

    printer.start = stop_during_print
    queue.start(True)
    wait(queue)
    assert queue.phase == "stopped"
    assert queue.job_states == ["finished", "waiting"]
    assert printer.calls.count("start") == 1


def test_queue_stop_during_upload_prevents_physical_start(tmp_path):
    printer = FakePrinter()
    stop = threading.Event()
    printer.upload = lambda *args: stop.set()
    with pytest.raises(QueueStopped):
        run_queue([Job(tmp_path / "input", tmp_path / "copy", "plate")], printer,
                  "run", timeout=10, between_seconds=5, emit=lambda e: None, stop=stop)
    assert "start" not in printer.calls


def test_queue_stop_after_start_event_prevents_physical_start(tmp_path):
    printer = FakePrinter()
    stop = threading.Event()
    with pytest.raises(QueueStopped):
        run_queue([Job(tmp_path / "input", tmp_path / "copy", "plate")], printer,
                  "run", timeout=10, between_seconds=5, emit=lambda e: stop.set(), stop=stop)
    assert "start" not in printer.calls


def test_network_and_config_errors_do_not_expose_secrets(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    add_file(queue, "first.3mf")
    queue.prepare()
    wait(queue)

    def fail(*args):
        raise ValueError("secret-access-code")

    monkeypatch.setattr(gui, "load", fail)
    queue.start(True)
    wait(queue)
    assert queue.phase == "error"
    assert "secret-access-code" not in json.dumps(queue.snapshot())


def request(queue, path, body=b"", *, token="test-token", origin=None, host="127.0.0.1:8765"):
    """Exercise the HTTP routes using streams, without network sockets."""
    handler = object.__new__(gui.Handler)
    handler.server = SimpleNamespace(reservations=queue, token="test-token",
                                     origin="http://127.0.0.1:8765")
    handler.path = path
    handler.headers = Message()
    handler.headers["Host"] = host
    handler.headers["Content-Length"] = str(len(body))
    handler.headers["X-A1print-Token"] = token
    if origin is not None:
        handler.headers["Origin"] = origin
    handler.rfile = io.BytesIO(body)
    handler.wfile = io.BytesIO()
    handler.send_response = lambda status: setattr(handler, "status", status)
    handler.send_header = lambda *args: None
    handler.end_headers = lambda: None
    handler.do_POST() if body else handler.do_GET()
    return handler.status, handler.wfile.getvalue()


@pytest.mark.parametrize("headers", [{"token": "wrong"}, {"host": "evil.example:8765"},
                                     {"origin": "https://evil.example"}])
def test_http_rejects_other_sites_and_invalid_sessions(tmp_path, headers):
    queue = reservations(tmp_path)
    status, _ = request(queue, "/api/start", b'{"confirmed":true}', **headers)
    assert status == 403 and queue.phase == "draft"


def test_http_upload_saves_copy_and_rejects_traversal(tmp_path):
    queue = reservations(tmp_path)
    status, body = request(queue, "/api/upload?name=model.stl", b"solid model")
    assert status == 200
    assert json.loads(body)["entries"][0]["name"] == "model.stl"
    assert (queue.root / queue.entries[0]["source"]).read_bytes() == b"solid model"
    status, _ = request(queue, "/api/upload?name=..%2Fescape.stl", b"data")
    assert status == 400 and len(queue.entries) == 1


def test_http_edit_cannot_inject_local_source_paths(tmp_path):
    queue = reservations(tmp_path)
    add_file(queue, "first.3mf")
    entry = queue.snapshot()["entries"][0]
    payload = json.dumps({"entries": [{**entry, "source": "/etc/passwd"}]}).encode()
    assert request(queue, "/api/entries", payload)[0] == 200
    assert queue.entries[0]["source"].startswith("inputs/")
    assert request(queue, "/api/entries", b'{"entries":[{"id":"invented","copies":1}]}')[0] == 400


def test_page_and_status_do_not_read_printer_config(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    monkeypatch.setattr(gui, "load", lambda *args: pytest.fail("read credentials"))
    status, html = request(queue, "/")
    assert status == 200 and b"__TOKEN__" not in html and b"test-token" in html
    assert request(queue, "/api/state")[0] == 200


def test_restore_rejects_paths_outside_managed_inputs(tmp_path):
    queue = reservations(tmp_path)
    (queue.root / "reservations.json").write_text(json.dumps([
        {"id": "bad", "source": "/etc/passwd", "copies": 1}]))
    with pytest.raises(ValueError, match="outside inputs"):
        reservations(tmp_path)


def test_gui_status_is_read_only_and_preserves_ready_queue(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    add_file(queue, "first.3mf")
    queue.prepare()
    wait(queue)
    printer = printer_stub(monkeypatch)
    queue.read_status()
    wait(queue)
    assert queue.phase == "ready" and queue.job_states == ["waiting"]
    snapshot = queue.snapshot()
    assert snapshot["printer_status"]["gcode_state"] == "IDLE"
    assert snapshot["status_updated_at"] is not None
    assert printer.calls == ["connect", "disconnect"]


def test_gui_swap_alone_works_without_reservations(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    printer = printer_stub(monkeypatch)
    queue.swap_now(True)
    wait(queue)
    assert queue.phase == "done" and queue.swap_state == "finished" and not queue.jobs
    assert printer.calls == ["connect", "idle", "upload", "idle", "start", "finish", "disconnect"]


def test_gui_adopts_current_print_for_swap_only(tmp_path, monkeypatch):
    from test_swap import AdoptPrinter
    queue = reservations(tmp_path)
    printer = AdoptPrinter()
    printer.connect = lambda: None
    printer.disconnect = lambda: None
    monkeypatch.setattr(gui, "load", lambda p: object())
    monkeypatch.setattr("a1print.mqtt.Printer", lambda p: printer)
    queue.swap_now(True, wait_current=True, current_swap="none")
    wait(queue)
    assert queue.phase == "done" and queue.swap_state == "finished"
    assert printer.calls[0] == "finish" and printer.calls.count("start") == 1


def test_gui_after_current_requires_no_embedded_swap(tmp_path):
    queue = reservations(tmp_path)
    for declaration in (None, "embedded", "unknown"):
        with pytest.raises(ValueError, match="Swapが含まれない"):
            queue.swap_now(True, wait_current=True, current_swap=declaration)
    assert queue.worker is None


def test_swap_registration_does_not_change_print_reservations(tmp_path, vendor_archive):
    queue = reservations(tmp_path)
    add_file(queue, "first.3mf")
    queue.prepare()
    wait(queue)
    before = queue.snapshot()
    queue.set_swap(vendor_archive)
    assert queue.phase == "ready" and queue.snapshot()["jobs"] == before["jobs"]
    restored = reservations(tmp_path)
    assert restored.swap_job.archive.read_bytes() == vendor_archive.read_bytes()
    assert restored.snapshot()["swap"]["name"] == vendor_archive.name
    assert restored.phase == "draft"


def test_http_swap_upload_rejects_non_original_and_preserves_registered_file(tmp_path, vendor_archive):
    queue = reservations(tmp_path)
    previous = queue.swap_job
    assert request(queue, "/api/upload?role=swap&name=wrong.3mf", b"wrong")[0] == 400
    assert queue.swap_job == previous
    assert request(queue, "/api/upload?role=swap&name=original.3mf", vendor_archive.read_bytes())[0] == 200
    assert queue.swap_name == "original.3mf" and not queue.entries


def test_http_new_actions_require_session_and_busy_prevents_conflicts(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    for route in ("/api/status", "/api/swap"):
        assert request(queue, route, b"{}", token="wrong")[0] == 403
    monkeypatch.setattr(queue, "_launch", lambda target: None)
    assert request(queue, "/api/status", b"{}")[0] == 200
    assert queue.phase == "checking"
    assert request(queue, "/api/swap", b'{"confirmed":true}')[0] == 400
    assert request(queue, "/api/status", b"{}")[0] == 400

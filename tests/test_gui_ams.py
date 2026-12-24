from __future__ import annotations

import json

import pytest

from a1print import gui
from test_ams import AMSPrinter
from test_gui import add_file, request, reservations, wait
from test_queue import archive


def test_gui_ams_selection_is_offline_saved_and_restored(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    monkeypatch.setattr(gui, "load", lambda *args: pytest.fail("read credentials"))
    status, body = request(queue, "/api/filament", b'{"use_ams":true,"mapping":[2,-1,0]}')
    assert status == 200
    assert json.loads(body)["filament_settings"] == {"use_ams": True, "mapping": [2, -1, 0]}
    assert reservations(tmp_path).filament_settings == queue.filament_settings


def test_changing_filament_invalidates_ready_jobs(tmp_path):
    queue = reservations(tmp_path)
    add_file(queue, "single.3mf")
    queue.prepare()
    wait(queue)
    assert queue.phase == "ready"
    queue.set_filament(True, [3])
    assert queue.phase == "draft" and not queue.jobs
    with pytest.raises(ValueError):
        queue.start(True)
    queue.prepare()
    wait(queue)
    assert queue.phase == "ready" and queue.jobs[0].ams_mapping == (3,)


@pytest.mark.parametrize("settings", [
    {"use_ams": True, "mapping": [4]}, {"use_ams": True, "mapping": [True]},
    {"use_ams": "true", "mapping": [0]}, {"use_ams": False, "mapping": [0]},
    {"use_ams": True, "mapping": "0"},
])
def test_invalid_gui_settings_do_not_change_the_queue(tmp_path, settings):
    queue = reservations(tmp_path)
    queue.set_filament(True, [0])
    before = queue.snapshot()
    status, _ = request(queue, "/api/filament", json.dumps(settings).encode())
    assert status == 400 and queue.snapshot() == before
    assert reservations(tmp_path).filament_settings == queue.filament_settings


def test_gui_settings_cannot_be_changed_while_busy(tmp_path):
    queue = reservations(tmp_path)
    queue.phase = "preparing"
    assert request(queue, "/api/filament", b'{"use_ams":true,"mapping":[0]}')[0] == 400
    assert not queue.filament_settings.use_ams


def test_gui_refuses_unassigned_used_filament_then_accepts_corrected_mapping(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    folder = queue.root / "inputs" / "multi"
    folder.mkdir(parents=True)
    queue.add(archive(folder / "multi.3mf", usage="0,20"))
    monkeypatch.setattr(gui, "load", lambda *a: pytest.fail("read credentials"))
    queue.set_filament(True, [0])
    queue.prepare()
    wait(queue)
    assert queue.phase == "error" and "2" in queue.message and not queue.jobs
    queue.set_filament(True, [-1, 2])
    queue.prepare()
    wait(queue)
    assert queue.phase == "ready"
    assert queue.snapshot()["jobs"][0]["ams_mapping"] == (-1, 2)


def test_gui_start_uses_the_prepared_ams_mapping(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    add_file(queue, "single.3mf")
    queue.set_filament(True, [1])
    queue.prepare()
    wait(queue)
    printer = AMSPrinter()
    printer.connect = lambda: None
    printer.disconnect = lambda: None
    monkeypatch.setattr(gui, "load", lambda *args: object())
    monkeypatch.setattr("a1print.mqtt.Printer", lambda *args: printer)
    assert request(queue, "/api/start", b'{"confirmed":true}')[0] == 200
    wait(queue)
    assert queue.phase == "done"
    assert printer.payloads[0]["print"]["use_ams"] is True
    assert printer.payloads[0]["print"]["ams_mapping"] == [1]


def test_gui_launch_argument_overrides_saved_assignment(tmp_path):
    queue = reservations(tmp_path)
    queue.set_filament(True, [0])
    restored = gui.Reservations(gui.Options(output=queue.root, ams_mapping=(3,)))
    assert restored.filament_settings.mapping == (3,)

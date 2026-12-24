from __future__ import annotations

import json

import pytest

from a1print.ams import read_ams_slots
from a1print.monitor import Completion, Monitor, public_status
from test_gui import add_file, printer_stub, request, reservations, wait


@pytest.fixture
def ams_report():
    return {"command": "push_status", "msg": 0, "gcode_state": "IDLE",
            "device_id": "private-device", "ams": {"tray_exist_bits": "7", "ams": [
                {"id": "0", "serial_number": "private-ams", "tray": [
                    {"id": "0", "tray_type": "PLA", "tray_color": "ff0000ff",
                     "tray_info_idx": "GFA00", "nozzle_temp_min": "190",
                     "nozzle_temp_max": 230, "tag_uid": "private-rfid"},
                    {"id": "1", "tray_type": "PETG", "tray_color": "00FF00FF"},
                    {"id": "2", "tray_type": "", "tray_color": "00000000"},
                    {"id": "3", "tray_type": "ABS"}]}]}}


def test_report_exposes_material_color_temperature_and_presence(ams_report):
    slots = public_status(ams_report)["ams_slots"]
    assert len(slots) == 4
    assert slots[0] == {"slot": 0, "present": True, "material": "PLA",
                        "color": "FF0000FF", "filament_id": "GFA00",
                        "nozzle_temp_min": 190, "nozzle_temp_max": 230}
    assert slots[1]["material"] == "PETG"
    assert slots[2]["present"] is True and slots[2]["material"] is None
    assert slots[2]["color"] is None
    assert slots[3]["present"] is False
    assert "private" not in json.dumps(public_status(ams_report))


@pytest.mark.parametrize("state,expected", [
    ({}, None), ({"ams": None}, None), ({"ams": {"ams": {}}}, None),
    ({"ams": {"ams": []}}, []), ({"ams": {"ams": [{"id": "0"}]}}, None),
    ({"ams": {"ams_exist_bits": "0", "ams": [{"id": "0", "tray": []}]}}, []),
])
def test_unavailable_and_disconnected_ams_are_distinct(state, expected):
    assert read_ams_slots(state) == expected


def test_invalid_values_are_unknown_and_missing_trays_keep_their_indices():
    slots = read_ams_slots({"ams": {"tray_exist_bits": "invalid", "ams": [
        {"id": "0", "tray": [{"id": "2", "tray_type": 123,
                                  "tray_color": "<script>", "nozzle_temp_min": True,
                                  "nozzle_temp_max": "999"}]}]}})
    assert [slot["slot"] for slot in slots] == [0, 1, 2, 3]
    assert all(slot["present"] is None for slot in slots)
    assert slots[2]["material"] is slots[2]["color"] is None
    assert slots[2]["nozzle_temp_min"] is slots[2]["nozzle_temp_max"] is None


def test_duplicate_tray_ids_are_unavailable():
    assert read_ams_slots({"ams": {"ams": [{"id": "0", "tray": [
        {"id": "0", "tray_type": "PLA"}, {"id": "0", "tray_type": "PETG"}]}]}}) is None


def test_presence_delta_keeps_materials_but_full_reply_can_clear_them(ams_report):
    completion = Completion("print")
    completion.update({**ams_report, "gcode_state": "RUNNING", "subtask_name": "print"})
    completion.update({"msg": 1, "ams": {"tray_exist_bits": "2"}})
    slots = public_status(completion.state)["ams_slots"]
    assert slots[0]["present"] is False and slots[1]["material"] == "PETG"
    assert ams_report["ams"]["tray_exist_bits"] == "7"
    completion.update({"msg": 0, "ams": {"ams": []}})
    assert public_status(completion.state)["ams_slots"] == []


def test_monitor_does_not_refresh_inventory_timestamp_for_unrelated_delta(ams_report):
    printer = ReadOnlyPrinter([
        {**ams_report, "gcode_state": "RUNNING", "subtask_name": "print"},
        {"gcode_state": "FINISH"}])
    statuses = []
    Monitor(printer).wait("print", 10, on_status=statuses.append)
    assert "ams_slots" in statuses[0] and "ams_slots" not in statuses[1]


class ReadOnlyPrinter:
    def __init__(self, reports):
        self.reports = iter(reports)
        self.requested = 0

    def reset_reports(self):
        pass

    def request_status(self):
        self.requested += 1

    def read_report(self):
        return next(self.reports)


def test_status_waits_for_inventory_after_an_early_delta(ams_report):
    printer = ReadOnlyPrinter([
        {"command": "push_status", "msg": 1, "gcode_state": "IDLE"},
        {"command": "push_status", "msg": 1, "ams": {"tray_exist_bits": "7"}},
        ams_report])
    status = Monitor(printer).snapshot(include_ams=True)
    assert read_ams_slots(status)[1]["material"] == "PETG"
    assert printer.requested == 1


def test_full_report_without_inventory_returns_without_inventing_slots():
    printer = ReadOnlyPrinter([{"command": "push_status", "msg": 0, "gcode_state": "IDLE"}])
    assert read_ams_slots(Monitor(printer).snapshot(include_ams=True)) is None


def test_gui_fetches_materials_without_starting_or_changing_assignments(tmp_path, monkeypatch, ams_report):
    queue = reservations(tmp_path)
    add_file(queue, "part.3mf")
    queue.set_filament(True, [1])
    queue.prepare()
    wait(queue)
    before = queue.snapshot()["jobs"]
    printer = printer_stub(monkeypatch)
    printer.request_status = lambda: setattr(printer, "reports", [ams_report])
    assert request(queue, "/api/status", b"{}")[0] == 200
    wait(queue)
    state = queue.snapshot()
    assert state["printer_status"]["ams_slots"][0]["material"] == "PLA"
    assert state["ams_updated_at"] is not None
    assert state["jobs"] == before and state["phase"] == "ready"
    assert queue.filament_settings.mapping == (1,)
    assert printer.calls == ["connect", "disconnect"]
    assert "private" not in json.dumps(state)
    queue._event({"event": "status", "status": {"mc_percent": 10}})
    assert queue.snapshot()["printer_status"]["ams_slots"] == state["printer_status"]["ams_slots"]
    assert queue.ams_updated_at == state["ams_updated_at"]
    printer.request_status = lambda: setattr(printer, "reports", [{"gcode_state": "IDLE"}])
    queue.read_status()
    wait(queue)
    assert queue.snapshot()["printer_status"]["ams_slots"] is None

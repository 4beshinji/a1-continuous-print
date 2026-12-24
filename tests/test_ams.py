from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import zipfile

import pytest

from a1print import orchestrator
from a1print.filament import FilamentSettings, parse_mapping, read_filament_usage
from a1print.mqtt import Printer, build_start_payload
from a1print.queue import run_queue
from a1print.slicer import prepare
from a1print.swap import prepare_swap
from test_queue import archive, FakePrinter, gcode


@pytest.mark.parametrize("text,expected", [("0", (0,)), (" 3 , 1 ", (3, 1)), ("-1,2", (-1, 2))])
def test_cli_mapping_uses_zero_based_slots(text, expected):
    assert parse_mapping(text) == expected


@pytest.mark.parametrize("value", ["", "4", "-2", "0,", "one", "0.0"])
def test_invalid_cli_mapping_is_rejected(value):
    with pytest.raises(ValueError):
        parse_mapping(value)


def test_mapping_preserves_unused_palette_indices():
    settings = FilamentSettings(True, (3, 1, 0))
    assert settings.mapping_for((0, 20, 0)) == (-1, 1, -1)
    # A shared assignment can be used by files with different palette sizes.
    assert settings.mapping_for((10,)) == (3,)


def test_missing_used_slot_is_rejected():
    with pytest.raises(ValueError, match="2"):
        FilamentSettings(True, (0,)).mapping_for((10, 20))
    with pytest.raises(ValueError, match="1"):
        FilamentSettings(True, (-1,)).mapping_for((10,))
    with pytest.raises(ValueError):
        FilamentSettings(True, (True,))


@pytest.mark.parametrize("usage", [(0,), (float("nan"),), (float("inf"),), (-1, 2)])
def test_invalid_usage_cannot_be_assigned(usage):
    with pytest.raises(ValueError):
        FilamentSettings(True, (0, 1)).mapping_for(usage)


def test_single_colour_from_ams_and_multicolour_archive_are_not_rewritten(tmp_path):
    source = archive(tmp_path / "multi.3mf", usage="10,0,20")
    original = source.read_bytes()
    job = prepare([source], tmp_path / "out", executable="unused",
                  filament_settings=FilamentSettings(True, (2, -1, 0)))[0]
    assert job.use_ams and job.ams_mapping == (2, -1, 0)
    assert job.filament_usage == (10, 0, 20)
    assert job.archive.read_bytes() == original == source.read_bytes()
    single = archive(tmp_path / "single.3mf")
    job = prepare([single], tmp_path / "single", executable="unused",
                  filament_settings=FilamentSettings(True, (3,)))[0]
    assert job.ams_mapping == (3,)


def test_multiple_plates_keep_their_own_full_mapping(tmp_path):
    source = tmp_path / "plates.3mf"
    with zipfile.ZipFile(source, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", gcode() + "; filament used [mm] = 20,0\n")
        zf.writestr("Metadata/plate_2.gcode", gcode() + "; filament used [mm] = 0,10\n")
    jobs = prepare([source], tmp_path / "out", executable="unused",
                   filament_settings=FilamentSettings(True, (2, 3)))
    assert [job.ams_mapping for job in jobs] == [(2, -1), (-1, 3)]


def compact_gcode(identity="3", amount="74987.72"):
    return (gcode().replace("02.07.01.62", "02.08.04.57")
            + f"; total filament length [mm] : {amount}\n"
            + f"; filament: {identity}\n"
            + "; filament_type = PETG;PETG;PETG;PETG\n")


def test_new_studio_header_preserves_project_filament_three(tmp_path):
    source = tmp_path / "a1.gcode.3mf"
    with zipfile.ZipFile(source, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", compact_gcode())
        zf.writestr("Metadata/slice_info.config", '<config><plate>'
                    '<metadata key="index" value="1"/>'
                    '<filament id="3" used_m="74.99"/></plate></config>')
    original = source.read_bytes()
    job = prepare([source], tmp_path / "out", executable="unused",
                  filament_settings=FilamentSettings(True, (-1, -1, 1)))[0]
    assert job.filament_usage == (0, 0, 74987.72, 0)
    assert job.ams_mapping == (-1, -1, 1, -1)
    assert job.archive.read_bytes() == original == source.read_bytes()
    with zipfile.ZipFile(source, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", compact_gcode())
        zf.writestr("Metadata/slice_info.config", '<config><plate>'
                    '<metadata key="index" value="1"/>'
                    '<filament id="2" used_m="74.99"/></plate></config>')
    with pytest.raises(ValueError, match="IDs disagree"):
        prepare([source], tmp_path / "bad", executable="unused",
                filament_settings=FilamentSettings(True, (-1, -1, 1)))


@pytest.mark.parametrize("identity,amount,expected", [
    ("1,3", "1607.54,228.32", (1607.54, 0, 228.32, 0)),
    ("1,3,4", "1195.72,640.08,161.63", (1195.72, 0, 640.08, 161.63)),
    ("1,2,3,4", "642.64,492.58,300.32,1296.74", (642.64, 492.58, 300.32, 1296.74)),
    ("3, 1", "20, 10", (10, 0, 20, 0)),
])
def test_compact_multicolor_lengths_follow_their_listed_ids(identity, amount, expected):
    assert read_filament_usage(compact_gcode(identity, amount)) == [expected]


@pytest.mark.parametrize("second_id,succeeds", [(3, True), (2, False)])
def test_compact_multicolor_keeps_project_indices_and_checks_slice_info(tmp_path, second_id, succeeds):
    source = tmp_path / "multi.gcode.3mf"
    with zipfile.ZipFile(source, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", compact_gcode("1,3", "1607.54,228.32"))
        zf.writestr("Metadata/slice_info.config", '<config><plate>'
                    '<metadata key="index" value="1"/><filament id="1" used_m="1.61"/>'
                    f'<filament id="{second_id}" used_m="0.23"/></plate></config>')
    settings = FilamentSettings(True, (2, 1, 0, 3))
    if succeeds:
        job = prepare([source], tmp_path / "out", executable="unused", filament_settings=settings)[0]
        assert job.ams_mapping == (2, -1, 0, -1)
    else:
        with pytest.raises(ValueError, match="IDs disagree"):
            prepare([source], tmp_path / "out", executable="unused", filament_settings=settings)


@pytest.mark.parametrize("identity,amount", [
    ("0", "20"), ("5", "20"), ("1,3", "20"), ("3", "nan"),
    ("3", "inf"), ("3", "-1"), ("3", "0"), ("3", "10,20"),
    ("1,3", "10,20,30"), ("1,5", "10,20"), ("3,3", "10,20"), ("0,1", "10,20"),
    ("1,", "10,20"), ("1,3", "10,"), ("1,3", "10,0"), ("1,3", "10,nan"),
])
def test_ambiguous_or_invalid_compact_usage_is_rejected(identity, amount):
    with pytest.raises(ValueError):
        read_filament_usage(compact_gcode(identity, amount))


@pytest.mark.parametrize("text", [
    compact_gcode().replace("; filament_type = PETG;PETG;PETG;PETG\n", ""),
    compact_gcode() + "; filament: 2\n",
    compact_gcode() + "; total filament length [mm] : 100\n",
    compact_gcode() + "; filament_type = PETG\n",
])
def test_incomplete_or_conflicting_compact_usage_is_rejected(text):
    with pytest.raises(ValueError):
        read_filament_usage(text)


@pytest.mark.parametrize("identity,succeeds", [(2, True), (1, False), (3, False)])
def test_explicit_slice_info_ids_must_match_gcode_usage(tmp_path, identity, succeeds):
    source = archive(tmp_path / "slice.3mf", usage="0,20")
    with zipfile.ZipFile(source, "a") as zf:
        zf.writestr("Metadata/slice_info.config", f'<config><plate>'
                    f'<metadata key="index" value="1"/>'
                    f'<filament id="{identity}" used_m="0.02"/></plate></config>')
    if succeeds:
        job = prepare([source], tmp_path / "out", executable="unused",
                      filament_settings=FilamentSettings(True, (-1, 1)))[0]
        assert job.ams_mapping == (-1, 1)
    else:
        with pytest.raises(ValueError):
            prepare([source], tmp_path / "out", executable="unused",
                    filament_settings=FilamentSettings(True, (-1, 1)))


def test_ams_preview_is_offline_and_exposes_mapping(tmp_path, monkeypatch, capsys):
    source = archive(tmp_path / "single.3mf")
    monkeypatch.setattr(orchestrator, "load", lambda *a: pytest.fail("read credentials"))
    assert orchestrator.main([str(source), "--ams-mapping", "1", "--output-dir",
                              str(tmp_path / "out")]) == 0
    assert json.loads(capsys.readouterr().out)["jobs"][0]["ams_mapping"] == [1]


def test_incomplete_mapping_stops_before_network(tmp_path, monkeypatch):
    source = archive(tmp_path / "multi.3mf", usage="10,20")
    monkeypatch.setattr(orchestrator, "load", lambda *a: pytest.fail("read credentials"))
    assert orchestrator.main([str(source), "--ams-mapping", "0", "--start", "--output-dir",
                              str(tmp_path / "out")]) == 1


def test_real_start_payload_with_ams_mapping():
    payload = build_start_payload("job.gcode.3mf", "Metadata/plate_1.gcode",
                                  use_ams=True, ams_mapping=(-1, 2))["print"]
    assert payload["use_ams"] is True and payload["ams_mapping"] == [-1, 2]
    with pytest.raises(ValueError):
        build_start_payload("job", "plate", use_ams=True)


class AMSPrinter(FakePrinter):
    def __init__(self):
        super().__init__()
        self.payloads = []

    def start(self, remote, plate, *, use_ams=False, ams_mapping=()):
        client = object.__new__(Printer)
        client._send = self.payloads.append
        Printer.start(client, remote, plate, use_ams=use_ams, ams_mapping=ams_mapping)
        super().start(remote, plate)

    def start_swap(self, remote, plate):
        client = object.__new__(Printer)
        client._send = self.payloads.append
        Printer.start_swap(client, remote, plate)
        FakePrinter.start(self, remote, plate)


def test_print_swap_print_preserves_ams_settings_and_swap_uses_no_ams(tmp_path, vendor_archive):
    source = archive(tmp_path / "multi.3mf", usage="0,20")
    jobs = prepare([source], tmp_path / "out", executable="unused",
                   filament_settings=FilamentSettings(True, (-1, 3)))
    printer = AMSPrinter()
    run_queue(jobs * 2, printer, "test", timeout=10, between_seconds=0, emit=lambda e: None,
              swap_job=prepare_swap(vendor_archive, tmp_path / "swap"))
    commands = [payload["print"] for payload in printer.payloads]
    assert [command["use_ams"] for command in commands] == [True, False, True]
    assert [command["ams_mapping"] for command in commands] == [[-1, 3], [], [-1, 3]]
    assert commands[1]["bed_leveling"] is False


def test_changed_job_mapping_is_rejected_before_upload(tmp_path):
    source = archive(tmp_path / "single.3mf")
    job = prepare([source], tmp_path / "out", executable="unused",
                  filament_settings=FilamentSettings(True, (1,)))[0]
    printer = AMSPrinter()
    with pytest.raises(ValueError):
        run_queue([replace(job, ams_mapping=(-1,))], printer, "test", timeout=10,
                  between_seconds=0, emit=lambda e: None)
    assert not printer.calls

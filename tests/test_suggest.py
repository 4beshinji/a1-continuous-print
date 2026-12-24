from __future__ import annotations

from pathlib import Path
import zipfile

from a1print import gui
from a1print.suggest import read_project_filaments, review_assignment, suggest_mapping
from test_queue import gcode

PLATE = """<plate><metadata key="index" value="{index}"/><metadata key="filament_maps" value="{maps}"/>{filaments}</plate>"""
FILAMENT = '<filament id="{id}" type="{type}" color="{color}" used_m="{used}"/>'


def sliced(path: Path, plates: dict[int, list[tuple]], *, maps="1 1 1 1", usage="0,0,20,0") -> Path:
    body = "".join(PLATE.format(index=index, maps=maps, filaments="".join(
        FILAMENT.format(id=i, type=t, color=c, used=u) for i, t, c, u in filaments))
        for index, filaments in plates.items())
    with zipfile.ZipFile(path, "w") as archive:
        for index in plates:
            archive.writestr(f"Metadata/plate_{index}.gcode", gcode() + f"; filament used [mm] = {usage}\n")
        archive.writestr("Metadata/slice_info.config", f"<config>{body}</config>")
    return path


def slot(number, material="PLA", color="FFFFFFFF", present=True):
    return {"slot": number, "present": present, "material": material, "color": color}


def test_reads_used_filaments_of_selected_plates_and_keeps_project_numbers(tmp_path: Path):
    source = sliced(tmp_path / "a.gcode.3mf", {1: [(4, "PLA", "#FFFFFF", "17.9")],
                                              2: [(3, "PETG", "#00ff00", "6.1"), (1, "PLA", "#000000", "0")]})
    info = read_project_filaments(source)
    assert info["sliced"] and info["count"] == 4
    assert info["filaments"] == [{"id": 3, "type": "PETG", "color": "00FF00"},
                                 {"id": 4, "type": "PLA", "color": "FFFFFF"}]
    selected = read_project_filaments(source, ["Metadata/plate_1.gcode"])
    assert selected["filaments"] == [{"id": 4, "type": "PLA", "color": "FFFFFF"}]


def test_unknown_metadata_stays_unknown(tmp_path: Path):
    stl = tmp_path / "part.stl"
    stl.write_text("solid")
    assert read_project_filaments(stl) == {"sliced": False, "count": None, "filaments": None}
    bare = tmp_path / "bare.gcode.3mf"
    with zipfile.ZipFile(bare, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", "G1\n")
        archive.writestr("Metadata/slice_info.config", "<config><plate>")
    assert read_project_filaments(bare) == {"sliced": True, "count": None, "filaments": None}
    assert read_project_filaments(tmp_path / "missing.3mf")["filaments"] is None
    assert suggest_mapping(None, [slot(0)]) is None
    assert suggest_mapping([{"id": 1, "type": "PLA", "color": None}], None) is None
    assert suggest_mapping([{"id": 1, "type": "PLA", "color": None}], []) is None


def test_candidates_prefer_colour_and_never_follow_the_number_alone():
    filaments = [{"id": 1, "type": "PETG", "color": "FFFFFF"}, {"id": 3, "type": "PLA", "color": "FFFFFF"},
                 {"id": 4, "type": "PLA", "color": "FFFFFF"}]
    slots = [slot(0, "PLA", "FF0000FF"), slot(1, "ABS"), slot(2), slot(3)]
    result = suggest_mapping(filaments, slots)
    # Filament 1 is PETG: slot 1 is not proposed just because the numbers line up.
    assert result["items"] == [{"id": 1, "slot": None, "basis": "none"},
                               {"id": 3, "slot": 2, "basis": "exact"},
                               {"id": 4, "slot": 3, "basis": "exact"}]
    assert result["mapping"] == [-1, -1, 2, 3]


def test_material_only_candidate_needs_a_single_loaded_slot():
    red = [{"id": 1, "type": "pla", "color": "FF0000"}]
    assert suggest_mapping(red, [slot(0, "PETG"), slot(2)])["items"] == [{"id": 1, "slot": 2, "basis": "material"}]
    assert suggest_mapping(red, [slot(1), slot(2)])["items"] == [{"id": 1, "slot": None, "basis": "choose"}]
    assert suggest_mapping(red, [slot(2, present=False)])["items"] == [{"id": 1, "slot": None, "basis": "none"}]
    assert suggest_mapping(red, [slot(2, material=None)])["items"] == [{"id": 1, "slot": None, "basis": "none"}]


def test_review_reports_missing_sources_and_reported_conflicts():
    info = {"count": 4, "filaments": [{"id": 3, "type": "PLA", "color": None}, {"id": 4, "type": "PLA", "color": None}]}
    assert review_assignment(info, False, (), None) == ([3, 4], [])
    assert review_assignment({"count": 1, "filaments": [{"id": 1, "type": "PLA", "color": None}]}, False, (), None) == ([], [])
    assert review_assignment({"count": None, "filaments": None}, True, (), None) == ([], [])
    slots = [slot(0, "PETG"), slot(1, present=False), slot(2), slot(3, material=None)]
    assert review_assignment(info, True, (-1, -1, 2), slots) == ([4], [])
    unassigned, warnings = review_assignment(info, True, (-1, -1, 0, 1), slots)
    assert unassigned == []
    assert warnings == [{"id": 3, "slot": 0, "problem": "material", "expected": "PLA", "loaded": "PETG"},
                        {"id": 4, "slot": 1, "problem": "empty"}]
    # Unknown telemetry is not treated as a conflict.
    assert review_assignment(info, True, (-1, -1, 3, 3), slots) == ([], [])
    assert review_assignment(info, True, (-1, -1, 0, 1), None) == ([], [])


def test_gui_state_offers_candidates_without_changing_the_saved_mapping(tmp_path: Path, vendor_archive):
    queue = gui.Reservations(gui.Options(output=tmp_path / "gui", ams_mapping=(0,)))
    folder = queue.root / "inputs" / "a"
    folder.mkdir(parents=True)
    queue.add(sliced(folder / "a.gcode.3mf", {1: [(3, "PLA", "#FFFFFF", "5")]}))
    entry = queue.snapshot()["entries"][0]
    assert entry["sliced"] and entry["unassigned"] == [3] and entry["suggestion"] is None
    queue._status({"gcode_state": "IDLE", "ams_slots": [slot(0, "PETG"), slot(2)]})
    entry = queue.snapshot()["entries"][0]
    assert entry["suggestion"] == {"mapping": [-1, -1, 2], "items": [{"id": 3, "slot": 2, "basis": "exact"}]}
    assert queue.filament_settings.mapping == (0,) and queue.phase == "draft"
    queue.set_filament(True, [0, -1, 0])
    entry = queue.snapshot()["entries"][0]
    assert entry["unassigned"] == [] and entry["filament_warnings"][0]["problem"] == "material"

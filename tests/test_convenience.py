from __future__ import annotations

import base64
import json
from pathlib import Path
import zipfile

import pytest

from a1print import gui, slicer
from a1print.diagnostics import diagnose
from a1print.filament import FilamentSettings
from a1print.preview import estimated_seconds, plate_preview
from test_gui import add_file, printer_stub, request, reservations, wait
from test_queue import archive, gcode

# Queue recovery stages Swap jobs; use the synthetic archive, not a local kit.
pytestmark = pytest.mark.usefixtures("vendor_archive")


def test_repeated_stl_is_sliced_and_verified_once_in_input_order(tmp_path, monkeypatch):
    source = tmp_path / "part.stl"
    source.write_text("solid part\nendsolid part\n")
    profiles = [tmp_path / f"{name}.json" for name in ("machine", "process", "filament")]
    for profile in profiles:
        profile.write_text("{}")
    slices, verified = [], []
    verify = slicer.verify_file

    def fake_slice(command, **kwargs):
        slices.append(command)
        folder = Path(command[command.index("--outputdir") + 1])
        archive(folder / "job.gcode.3mf", plates=(2, 1))

    def verify_once(*args, **kwargs):
        verified.append(args[0])
        return verify(*args, **kwargs)

    monkeypatch.setattr(slicer.subprocess, "run", fake_slice)
    monkeypatch.setattr(slicer, "verify_file", verify_once)
    jobs = slicer.prepare([source] * 10, tmp_path / "out", executable="mock",
                          machine=profiles[0], process=profiles[1], filament=profiles[2])
    assert len(slices) == len(verified) == 1
    assert [j.plate for j in jobs] == ["Metadata/plate_1.gcode", "Metadata/plate_2.gcode"] * 10
    assert len({j.archive for j in jobs}) == 1
    source.write_text("changed")
    assert jobs[0].archive.is_file()


def test_shared_archive_has_independent_assignments_and_plate_selection(tmp_path):
    source = archive(tmp_path / "model.3mf", plates=(1, 2), usage="0,20")
    raw = source.read_bytes()
    jobs = slicer.prepare([source, source], tmp_path / "out", executable="unused",
                          source_settings=[FilamentSettings(True, (-1, 0)), FilamentSettings(True, (-1, 3))],
                          source_plates=[["Metadata/plate_2.gcode"], None])
    assert [j.ams_mapping for j in jobs] == [(-1, 0), (-1, 3), (-1, 3)]
    assert [j.input_index for j in jobs] == [1, 2, 2]
    assert len({j.archive for j in jobs}) == 1
    assert jobs[0].archive.read_bytes() == raw


def test_invalid_unselected_plate_still_fails_validation(tmp_path):
    source = archive(tmp_path / "model.3mf")
    with zipfile.ZipFile(source, "a") as zf:
        zf.writestr("Metadata/plate_2.gcode", "invalid")
    with pytest.raises(ValueError):
        slicer.prepare([source], tmp_path / "out", executable="unused",
                       source_plates=[["Metadata/plate_1.gcode"]])


@pytest.mark.parametrize("percent", [50, 124, 166])
def test_gui_per_reservation_settings_survive_restart_and_reorder(tmp_path, percent):
    queue = reservations(tmp_path)
    add_file(queue, "a.3mf")
    add_file(queue, "b.3mf")
    entries = queue.snapshot()["entries"]
    queue.edit([{**entries[1], "copies": 2, "speed_percent": percent,
                 "filament": {"use_ams": True, "mapping": [3]}}, entries[0]])
    restored = reservations(tmp_path)
    assert restored.snapshot()["entries"] == queue.snapshot()["entries"]
    restored.prepare()
    wait(restored)
    assert restored.phase == "ready"
    assert [j.speed_percent for j in restored.jobs] == [percent, percent, 100]
    assert [j.ams_mapping for j in restored.jobs] == [(3,), (3,), ()]
    assert restored.jobs[0].archive == restored.jobs[1].archive


@pytest.mark.parametrize("change", [{"speed_percent": True}, {"speed_percent": 75},
                                   {"filament": {"use_ams": True, "mapping": [4]}}])
def test_bad_reservation_settings_do_not_mutate_ready_queue(tmp_path, change):
    queue = reservations(tmp_path)
    add_file(queue, "a.3mf")
    queue.prepare()
    wait(queue)
    before = queue.snapshot()
    with pytest.raises(ValueError):
        queue.edit([{**before["entries"][0], **change}])
    assert queue.snapshot() == before


@pytest.mark.parametrize("percent", [None, 124, 166])
def test_restart_requeues_only_unsubmitted_plates_of_multi_plate_archive(tmp_path, monkeypatch, percent):
    queue = reservations(tmp_path)
    add_file(queue, "multi.3mf", plates=(1, 2, 3))
    queue.edit([{**queue.snapshot()["entries"][0], "speed_percent": percent}])
    queue.prepare()
    wait(queue)
    printer = printer_stub(monkeypatch)
    original = printer.start

    def stop_after_start(*args):
        queue.request_stop()
        original(*args)

    printer.start = stop_after_start
    queue.start(True)
    wait(queue)
    assert queue.job_states == ["finished", "waiting", "waiting"]
    restored = reservations(tmp_path)
    assert restored.phase == "draft" and restored.worker is None
    assert [j["state"] for j in restored.snapshot()["recovery"]["jobs"]] == ["finished", "waiting", "waiting"]
    monkeypatch.setattr(gui, "load", lambda *args: pytest.fail("requeue contacted printer"))
    assert request(restored, "/api/requeue", b'{}')[0] == 200
    assert restored.phase == "draft"
    restarted = reservations(tmp_path)
    restarted.prepare()
    wait(restarted)
    assert restarted.phase == "ready"
    assert [j.plate for j in restarted.jobs] == ["Metadata/plate_2.gcode", "Metadata/plate_3.gcode"]
    assert [j.speed_percent for j in restarted.jobs] == [percent, percent]
    with zipfile.ZipFile(restarted.jobs[0].archive) as zf:
        assert "Metadata/plate_1.gcode" in zf.namelist()
    with pytest.raises(ValueError, match="再予約済み"):
        restored.requeue_remaining([])


@pytest.mark.parametrize("include_unknown", [False, True])
def test_unknown_print_is_only_requeued_on_explicit_selection(tmp_path, monkeypatch, include_unknown):
    queue = reservations(tmp_path)
    add_file(queue, "a.3mf", plates=(1, 2))
    queue.prepare()
    wait(queue)
    printer_stub(monkeypatch, fail_at=1)
    queue.start(True)
    wait(queue)
    assert [j["state"] for j in queue.snapshot()["recovery"]["jobs"]] == ["unknown", "waiting"]
    with pytest.raises(ValueError):
        queue.requeue_remaining([2])
    queue.requeue_remaining([1] if include_unknown else [])
    queue.prepare()
    wait(queue)
    assert [j.plate for j in queue.jobs] == (["Metadata/plate_1.gcode", "Metadata/plate_2.gcode"]
                                            if include_unknown else ["Metadata/plate_2.gcode"])


def test_swap_failure_preserves_print_completion_separately(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    add_file(queue, "a.3mf", plates=(1, 2))
    queue.prepare()
    wait(queue)
    printer_stub(monkeypatch, fail_at=2)
    queue.start(True)
    wait(queue)
    history = reservations(tmp_path).snapshot()["recovery"]
    assert [j["state"] for j in history["jobs"]] == ["finished", "waiting"]
    assert history["swaps"] == [{"after_print": 1, "state": "unknown"}]
    queue.requeue_remaining([])
    queue.prepare()
    wait(queue)
    assert [j.plate for j in queue.jobs] == ["Metadata/plate_2.gcode"]


def test_requeue_rejects_modified_archive_without_changing_reservations(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    add_file(queue, "a.3mf")
    queue.prepare()
    wait(queue)
    monkeypatch.setattr(queue, "_launch", lambda target: None)
    queue.start(True)
    queue.phase = "stopped"
    before = queue.entries.copy()
    queue.jobs[0].archive.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="変更"):
        queue.requeue_remaining([])
    assert queue.entries == before


def test_progress_save_failure_prevents_submission(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    add_file(queue, "a.3mf")
    queue.prepare()
    wait(queue)
    monkeypatch.setattr(gui, "load", lambda *args: pytest.fail("must not connect"))

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(gui, "save_json", fail)
    with pytest.raises(OSError):
        queue.start(True)
    assert queue.phase == "ready" and queue.operation is None


def test_requeue_sparse_ams_mapping_only_applies_to_remaining_plate(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    source = add_file(queue, "multi.3mf")
    with zipfile.ZipFile(source, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", gcode() + "; filament used [mm] = 20,0\n")
        zf.writestr("Metadata/plate_2.gcode", gcode() + "; filament used [mm] = 0,20\n")
    queue.set_filament(True, [0, 3])
    queue.prepare()
    wait(queue)
    monkeypatch.setattr(queue, "_launch", lambda target: None)
    queue.start(True)
    queue._event({"event": "finished", "index": 1})
    restored = reservations(tmp_path)
    restored.requeue_remaining([])
    restored.prepare()
    wait(restored)
    assert restored.phase == "ready"
    assert [j.ams_mapping for j in restored.jobs] == [(-1, 3)]


def test_requeue_many_ams_copies_merges_compatible_masks_without_losing_order(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    source = add_file(queue, "multi.3mf")
    with zipfile.ZipFile(source, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", gcode() + "; filament used [mm] = 20,0\n")
        zf.writestr("Metadata/plate_2.gcode", gcode() + "; filament used [mm] = 0,20\n")
    queue.set_filament(True, [0, 3])
    queue.edit([{**queue.snapshot()["entries"][0], "copies": 100}])
    queue.prepare()
    wait(queue)
    monkeypatch.setattr(queue, "_launch", lambda target: None)
    queue.start(True)
    queue._event({"event": "finished", "index": 1})
    restored = reservations(tmp_path)
    restored.requeue_remaining([])
    assert len(restored.entries) == 1
    assert restored.entries[0]["filament"]["mapping"] == [0, 3]
    restored.prepare()
    wait(restored)
    assert restored.phase == "ready"
    assert len(restored.jobs) == 199
    assert [j.ams_mapping for j in restored.jobs] == [(-1, 3)] + [(0, -1), (-1, 3)] * 99


def test_requeue_never_merges_conflicting_slot_assignments(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    source = add_file(queue, "a.3mf")
    queue.add(source)
    first, second = queue.snapshot()["entries"]
    queue.edit([{**first, "filament": {"use_ams": True, "mapping": [0]}},
                {**second, "filament": {"use_ams": True, "mapping": [3]}}])
    queue.prepare()
    wait(queue)
    monkeypatch.setattr(queue, "_launch", lambda target: None)
    queue.start(True)
    restored = reservations(tmp_path)
    restored.requeue_remaining([])
    assert len(restored.entries) == 2
    restored.prepare()
    wait(restored)
    assert restored.phase == "ready"
    assert [j.ams_mapping for j in restored.jobs] == [(0,), (3,)]


@pytest.mark.parametrize("reason,code", [
    ("start not confirmed; no retry", "start_unconfirmed"),
    ("printer job identity changed", "job_changed"),
    ("printer is not idle", "printer_busy"),
    ("print stopped in PAUSE; queue will not advance", "printer_paused"),
])
def test_diagnostics_offer_specific_actions(reason, code):
    result = diagnose(RuntimeError(reason), "operation")
    assert result["code"] == code and result["action"]


@pytest.mark.parametrize("stage", ["configuration", "connect", "operation"])
def test_diagnostics_never_echo_unknown_transport_details(stage):
    result = diagnose(OSError("secret-address secret-serial secret-code"), stage)
    assert "secret" not in json.dumps(result)


def profile_files(tmp_path):
    profile = {"name": "0.4 PLA", "executable": "studio"}
    for key in ("machine", "process", "filament"):
        path = tmp_path / f"{key}.json"
        path.write_text("{}")
        profile[key] = str(path)
    return profile


def test_profiles_are_saved_selected_and_used_offline(tmp_path, monkeypatch):
    queue = reservations(tmp_path)
    profile = profile_files(tmp_path)
    monkeypatch.setattr(gui, "load", lambda *args: pytest.fail("credentials read"))
    status, _ = request(queue, "/api/profile", json.dumps({"profile": profile}).encode())
    assert status == 200
    restored = reservations(tmp_path)
    assert restored._slicer_options() == {"executable": "studio", **{key: Path(profile[key]) for key in ("machine", "process", "filament")}}
    restored.set_profile(selected=None)
    assert not restored.snapshot()["profiles"]
    restored.set_profile(selected=profile["name"])
    assert restored.snapshot()["profiles"]


def test_launch_profiles_override_saved_profiles(tmp_path):
    queue = reservations(tmp_path)
    queue.set_profile(profile_files(tmp_path))
    explicit = gui.Reservations(gui.Options(output=queue.root, slicer="override", machine=Path("machine"),
                                           process=Path("process"), filament=Path("filament")))
    assert explicit._slicer_options() == {"executable": "override", "machine": Path("machine"),
                                          "process": Path("process"), "filament": Path("filament")}
    assert explicit.snapshot()["profile_override"]


def test_invalid_profile_save_preserves_ready_jobs(tmp_path):
    queue = reservations(tmp_path)
    add_file(queue, "a.3mf")
    queue.prepare()
    wait(queue)
    before = queue.snapshot()
    with pytest.raises(ValueError):
        queue.set_profile({**profile_files(tmp_path), "machine": "/missing.json"})
    assert queue.snapshot() == before


@pytest.mark.parametrize("value,seconds", [("1h 2m 3s", 3723), ("2d 1h", 176400),
                                          ("40s", 40), ("0s", None), ("nan", None),
                                          ("1h 2h", None), ("1m garbage", None)])
def test_optional_time_estimates(value, seconds):
    assert estimated_seconds(f"; estimated printing time (normal mode) = {value}\n") == seconds


def test_conflicting_or_model_only_time_is_unknown():
    assert estimated_seconds("; model printing time: 2h\n") is None
    assert estimated_seconds("; estimated printing time (normal mode) = 1h\n; total estimated time: 2h\n") is None
    assert estimated_seconds("; model printing time: 1h; total estimated time: 1h 10m\n") == 4200


def test_thumbnail_api_is_authenticated_and_scoped_to_prepared_run(tmp_path):
    queue = reservations(tmp_path)
    source = add_file(queue, "a.3mf")
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=")
    with zipfile.ZipFile(source, "a") as zf:
        zf.writestr("Metadata/plate_1.png", png)
    queue.prepare()
    wait(queue)
    path = queue.snapshot()["jobs"][0]["thumbnail"]
    assert path.startswith("/api/thumbnail?")
    assert request(queue, path, token="wrong")[0] == 403
    status, body = request(queue, path)
    assert status == 200
    assert base64.b64decode(json.loads(body)["thumbnail"].split(",")[1]) == png
    queue.edit(queue.snapshot()["entries"])
    assert request(queue, path)[0] == 404


@pytest.mark.parametrize("raw", [b"<svg onload='alert(1)'></svg>", b"\x89PNG\r\n\x1a\n" + b"x" * (512 * 1024)])
def test_preview_ignores_non_png_or_oversized_images(tmp_path, raw):
    source = archive(tmp_path / "a.3mf")
    with zipfile.ZipFile(source, "a") as zf:
        zf.writestr("Metadata/plate_1.png", raw)
    with zipfile.ZipFile(source) as zf:
        assert plate_preview(zf, "Metadata/plate_1.gcode", "")[1] is None

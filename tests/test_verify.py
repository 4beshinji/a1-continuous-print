from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from a1swap.cli import main
from a1swap import macro as swap_macro
from a1swap.macro import MacroError, load_canonical_macro
from a1swap.verify import verify_file, verify_gcode
from conftest import SYNTHETIC_MACRO


pytestmark = pytest.mark.usefixtures("kit_macro")


def gcode(nozzle: str = "0.4", *, model: str = "Bambu Lab A1") -> str:
    official_end = "\\n".join(
        [
            "M140 S0",
            "M104 S0",
            "G392 S0",
            "G92 E0",
            "M220 S100",
            "M201.2 K1.0",
            "M73.2 R1.0",
            "M1002 set_gcode_claim_speed_level : 0",
            ";=====printer finish sound=====",
            "M17",
            "M1006 S1",
            "M18 X Y Z",
        ]
    )
    return (
        "; HEADER_BLOCK_START\n"
        "; BambuStudio 02.07.01.62\n"
        f"; printer_model = {model}\n"
        f"; nozzle_diameter = {nozzle}\n"
        f"; machine_end_gcode = {official_end}\n"
        "; CONFIG_BLOCK_START\n"
        "M140 S0\n"
        "M104 S0\n"
        "M1002 set_gcode_claim_speed_level : 0\n"
        "; [tl-swap-injected] BEGIN -- TL-Swap\n"
        f"{SYNTHETIC_MACRO}\n"
        "; [tl-swap-injected] END\n"
        ";=====printer finish sound=====\n"
        "M18 X Y Z\n"
    )


@pytest.mark.parametrize("nozzle", ["0.2", "0.4", "0.6", "0.8"])
def test_supported_nozzles_pass(nozzle: str) -> None:
    result = verify_gcode(gcode(nozzle))
    assert result.ok, result.reasons
    assert result.nozzle == nozzle


@pytest.mark.parametrize("version", ["02.08.04.57", "03.00.00.01"])
def test_studio_version_does_not_override_content_checks(version: str) -> None:
    text = gcode().replace("02.07.01.62", version)
    result = verify_gcode(text)
    assert result.ok, result.reasons
    assert result.studio_version == ".".join(str(int(part)) for part in version.split("."))
    assert not verify_gcode(text.replace("Bambu Lab A1", "Bambu Lab X1 Carbon")).ok
    assert not verify_gcode(text.replace("G1 Y266 F2000", "G1 Y265 F2000", 1)).ok
    assert not verify_gcode(text.replace("M18 X Y Z", "M17", 1)).ok


@pytest.mark.parametrize("header,reason", [
    ("", "version metadata is missing"),
    ("; BambuStudio 02.07.01.62\n; BambuStudio 02.08.04.57\n", "version metadata is conflicting"),
])
def test_missing_or_conflicting_studio_version_fails(header: str, reason: str) -> None:
    result = verify_gcode(gcode().replace("; BambuStudio 02.07.01.62\n", header))
    assert not result.ok
    assert any(reason in issue for issue in result.reasons)


def test_raw_gcode_and_all_3mf_plates_pass(tmp_path: Path) -> None:
    raw = tmp_path / "plate.gcode"
    raw.write_text(gcode("0.2"))
    assert verify_file(raw).exit_code == 0

    archive = tmp_path / "plates.gcode.3mf"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("Metadata/plate_2.gcode", gcode("0.6"))
        zf.writestr("Metadata/plate_1.gcode", gcode("0.4"))
    result = verify_file(archive)
    assert result.exit_code == 0
    assert [plate.nozzle for plate in result.plates] == ["0.4", "0.6"]


@pytest.mark.parametrize(
    "broken",
    [
        lambda text: text.replace("; [tl-swap-injected] END", "", 1),
        lambda text: text.replace("G1 Y266 F2000", "G1 Y265 F2000", 1),
        lambda text: text.replace("Bambu Lab A1", "Bambu Lab A1 mini", 1),
        lambda text: text.replace("nozzle_diameter = 0.4", "nozzle_diameter = 0.3", 1),
        lambda text: text.replace("M1002 set_gcode_claim_speed_level : 0", "M1002 speed", 1),
        lambda text: text.replace("M140 S0\n", "", 1),
        lambda text: text.replace("M18 X Y Z", "M18 X Y Z\nM1002 set_gcode_claim_speed_level : 0", 1),
    ],
)
def test_safety_mutations_fail(broken) -> None:
    result = verify_gcode(broken(gcode()))
    assert not result.ok


def test_bad_zip_and_missing_gcode_are_input_errors(tmp_path: Path) -> None:
    bad = tmp_path / "bad.gcode.3mf"
    bad.write_bytes(b"not a zip")
    assert verify_file(bad).exit_code == 2

    empty = tmp_path / "empty.gcode.3mf"
    with zipfile.ZipFile(empty, "w") as zf:
        zf.writestr("Metadata/project_settings.config", "{}")
    assert verify_file(empty).exit_code == 2


def test_cli_reports_plate_reason_and_exit_code(tmp_path: Path, capsys) -> None:
    path = tmp_path / "bad.gcode"
    path.write_text(gcode().replace("Bambu Lab A1", "Bambu Lab A1 mini", 1))
    assert main(["verify", str(path)]) == 1
    output = capsys.readouterr().out
    assert "FAIL" in output
    assert "A1 mini" in output


def ordinary_gcode(body: str = "") -> str:
    lines = gcode().splitlines()
    begin = next(i for i, line in enumerate(lines) if "BEGIN" in line)
    end = next(i for i, line in enumerate(lines) if "injected] END" in line)
    return "\n".join(lines[:begin] + body.splitlines() + lines[end + 1:]) + "\n"


def test_crlf_kit_macro_matches_lf_export(kit_macro: Path) -> None:
    text = gcode()
    kit_macro.write_bytes(kit_macro.read_text().replace("\n", "\r\n").encode())
    assert verify_gcode(text).ok


def test_modified_or_missing_kit_macro_is_an_input_error(
    kit_macro: Path, tmp_path: Path, monkeypatch, capsys,
) -> None:
    export = tmp_path / "plate.gcode"
    export.write_text(gcode())
    edited = tmp_path / "edited.txt"
    edited.write_text(kit_macro.read_text().replace("Y266", "Y265"))
    assert main(["verify", "--macro", str(kit_macro), str(export)]) == 0
    assert main(["verify", "--macro", str(edited), str(export)]) == 2
    assert "unrecognized TL-Swap macro" in capsys.readouterr().out

    monkeypatch.setattr(swap_macro, "default_macro_source", lambda: None)
    assert verify_file(export).exit_code == 2
    with pytest.raises(MacroError, match="not found"):
        verify_gcode(export.read_text())


def test_ordinary_check_detects_unmarked_macro_without_kit(kit_macro: Path, monkeypatch) -> None:
    macro = load_canonical_macro()
    monkeypatch.setattr(swap_macro, "default_macro_source", lambda: None)
    assert verify_gcode(ordinary_gcode(), require_swap=False).ok
    result = verify_gcode(ordinary_gcode(macro), require_swap=False)
    assert any("contains TL-Swap" in reason for reason in result.reasons)

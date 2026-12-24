"""Synthetic vendor fixture: never package or redistribute the supplied kit."""

import hashlib
from pathlib import Path
import zipfile

import pytest

from a1swap import macro as swap_macro

# Made-up motion carrying only the tokens the verifier requires, not vendor G-code.
SYNTHETIC_MACRO = """; synthetic Swap macro
G91
G380 S2 Z1 F100
G90
M211 X0 Y0 Z0
G1 Y266 F2000
G1 Y-2 F2000
"""


@pytest.fixture
def kit_macro(tmp_path, monkeypatch):
    """Recognize a synthetic macro at a temporary kit location."""
    source = tmp_path / "kit" / "macro.txt"
    source.parent.mkdir()
    source.write_text(SYNTHETIC_MACRO)
    signature = swap_macro.command_signature(SYNTHETIC_MACRO)
    monkeypatch.setattr(swap_macro, "MACRO_COMMAND_COUNT", len(signature))
    monkeypatch.setattr(swap_macro, "MACRO_SIGNATURE_SHA256",
                        hashlib.sha256("\n".join(signature).encode()).hexdigest())
    monkeypatch.setattr(swap_macro, "default_macro_source", lambda: source)
    return source


@pytest.fixture
def vendor_archive(tmp_path, monkeypatch):
    source = tmp_path / "vendor" / "test-vendor.3mf"
    source.parent.mkdir()
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", "; synthetic Swap fixture\nM400\n")
    # Exercise original-byte enforcement using a synthetic recognized revision.
    monkeypatch.setattr("a1print.swap.VENDOR_ARCHIVE_SHA256", hashlib.sha256(source.read_bytes()).hexdigest())
    monkeypatch.setattr("a1print.gui.default_swap_source", lambda: source)
    monkeypatch.setattr("a1print.orchestrator.default_swap_source", lambda: source)
    return source

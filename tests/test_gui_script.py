"""Optional Node smoke tests execute actual GUI handlers without a browser or network."""

from pathlib import Path
import shutil
import subprocess

import pytest


def test_gui_handlers_offline():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is not installed; run node tests/gui_smoke.mjs separately")
    result = subprocess.run([node, str(Path(__file__).with_name("gui_smoke.mjs"))],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr

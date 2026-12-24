from __future__ import annotations

import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from a1print import gui, orchestrator
from a1print.config import load_gui_defaults
from a1print.mqtt import Printer
from test_queue import archive


@pytest.fixture(autouse=True)
def vendor_file(vendor_archive):
    return vendor_archive


def test_gui_defaults_ignore_credentials_and_resolve_paths(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text('[printer]\naccess_code = 12345\n[gui]\nwatch_dirs = ["queue_folder", "/srv/exports"]\n'
                    'port = 9000\nopen_browser = false\ntimeout = 86400\n')
    assert load_gui_defaults(path) == {
        "watch_dirs": (tmp_path / "queue_folder", Path("/srv/exports")),
        "port": 9000, "open_browser": False, "timeout": 86400.0}
    assert load_gui_defaults(tmp_path / "absent.toml") == {}
    path.write_text('[printer]\nhost = "dummy"\n')
    assert load_gui_defaults(path) == {}


@pytest.mark.parametrize("body,reason", [
    ('ams_mapping = "0"', "unknown"), ('watch_dirs = "queue"', "watch_dirs"), ("port = 70000", "port"),
    ('open_browser = "no"', "open_browser"), ("timeout = 0", "timeout"), ("swap_job = 3", "swap_job"),
])
def test_invalid_gui_defaults_are_rejected(tmp_path: Path, body: str, reason: str):
    path = tmp_path / "config.toml"
    path.write_text(f"[gui]\n{body}\n")
    with pytest.raises(ValueError, match=reason):
        load_gui_defaults(path)


def launch(monkeypatch, argv: list[str]) -> SimpleNamespace:
    """Run the GUI entry point up to serving, with no sockets, browser or printer."""
    seen = SimpleNamespace(opened=False)

    def reservations(options):
        seen.options = options
        return SimpleNamespace(watcher=None, stop=threading.Event())

    class Server:
        def __init__(self, port, queue):
            seen.port, self.reservations, self.origin = port, queue, "http://127.0.0.1"

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    monkeypatch.setattr(gui, "Reservations", reservations)
    monkeypatch.setattr(gui, "Server", Server)
    monkeypatch.setattr(gui, "load", lambda *a: pytest.fail("startup read credentials"))
    monkeypatch.setattr(gui.webbrowser, "open", lambda *a: setattr(seen, "opened", True))
    assert gui.main(argv) == 0
    return seen


def test_gui_starts_from_config_defaults_and_arguments_win(tmp_path: Path, monkeypatch, capsys):
    config = tmp_path / "config.toml"
    config.write_text('[gui]\nwatch_dirs = ["exports"]\nport = 9000\nopen_browser = false\nswap_timeout = 900\n')
    seen = launch(monkeypatch, ["--config", str(config)])
    assert seen.port == 9000 and not seen.opened
    assert seen.options.watch_dirs == (tmp_path / "exports",)
    assert (seen.options.timeout, seen.options.between_seconds, seen.options.swap_timeout) == (43200, 5, 900)

    other = tmp_path / "other"
    seen = launch(monkeypatch, ["--config", str(config), "--port", "0", "--watch-dir", str(other), "--swap-timeout", "60"])
    assert seen.port == 0 and seen.options.watch_dirs == (other,) and seen.options.swap_timeout == 60

    seen = launch(monkeypatch, ["--config", str(tmp_path / "absent.toml")])
    assert seen.port == 8765 and seen.opened and seen.options.watch_dirs == ()

    config.write_text("[gui]\nunexpected = 1\n")
    with pytest.raises(SystemExit):
        gui.main(["--config", str(config)])
    assert "unexpected" in capsys.readouterr().err


def prepared(capsys) -> list[dict]:
    return json.loads(capsys.readouterr().out)["jobs"]


def test_copies_repeat_each_input_in_a_row_and_stay_offline(tmp_path: Path, monkeypatch, capsys):
    first = archive(tmp_path / "first.gcode.3mf", plates=(1, 2))
    second = archive(tmp_path / "second.gcode.3mf")
    monkeypatch.setattr(orchestrator, "load", lambda *a: pytest.fail("preview read credentials"))
    monkeypatch.setattr(Printer, "connect", lambda *a: pytest.fail("preview connected"))
    assert orchestrator.main([str(first), str(second), "--copies", "2", "--output-dir", str(tmp_path / "out")]) == 0
    jobs = prepared(capsys)
    assert [(Path(j["source"]).name, j["plate"][-13:]) for j in jobs] == [
        ("first.gcode.3mf", "plate_1.gcode"), ("first.gcode.3mf", "plate_2.gcode"),
        ("first.gcode.3mf", "plate_1.gcode"), ("first.gcode.3mf", "plate_2.gcode"),
        ("second.gcode.3mf", "plate_1.gcode"), ("second.gcode.3mf", "plate_1.gcode")]
    # Repeats share one prepared archive per input.
    assert len({j["archive"] for j in jobs}) == 2


def test_plates_select_numbers_in_ascending_order_from_every_input(tmp_path: Path, capsys):
    source = archive(tmp_path / "multi.gcode.3mf", plates=(1, 2, 3))
    assert orchestrator.main([str(source), "--plates", "3,1", "--copies", "2",
                              "--output-dir", str(tmp_path / "out")]) == 0
    assert [j["plate"] for j in prepared(capsys)] == ["Metadata/plate_1.gcode", "Metadata/plate_3.gcode"] * 2
    assert orchestrator.main([str(source), "--plates", "4", "--output-dir", str(tmp_path / "out")]) == 1
    assert "missing" in json.loads(capsys.readouterr().out)["reason"]


@pytest.mark.parametrize("argv", [["--copies", "0"], ["--copies", "101"], ["--copies", "x"],
                                  ["--plates", "0"], ["--plates", "1,1"], ["--plates", "1,,2"], ["--plates", "a"]])
def test_invalid_copies_and_plates_fail_at_argument_parsing(argv):
    with pytest.raises(SystemExit):
        orchestrator.main(["part.gcode.3mf", *argv])


@pytest.mark.parametrize("argv", [["--status", "--copies", "2"], ["--swap-only", "--plates", "1"]])
def test_copies_and_plates_need_print_inputs(argv, monkeypatch, capsys):
    monkeypatch.setattr(Printer, "connect", lambda *a: pytest.fail("connected"))
    assert orchestrator.main(argv) == 1
    assert "--copies and --plates" in json.loads(capsys.readouterr().out)["reason"]

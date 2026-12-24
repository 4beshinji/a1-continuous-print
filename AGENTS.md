# Repository Guidelines

## Project Structure & Module Organization

`a1swap/` owns the read-only export verifier and recognizes the TL-Swap macro, which `macro.py` reads from the local vendor kit and checks against a stored fingerprint; never commit the macro text. `a1print/` adds a small file/directory print queue: `orchestrator.py` owns the CLI, `queue.py` sequences jobs, `slicer.py` wraps Bambu Studio and copies inputs without editing G-code, `filament.py` validates explicit AMS Lite slot assignments while preserving project filament indices, `ftps.py` uploads jobs, `mqtt.py` owns transport, `submit.py` uploads/starts once, `monitor.py` reads state and correlates completion, `archive.py` shares streamed archive hashing and sliced 3MF validation, `watch.py` ingests stable folder exports, `requests.py` manages independent print requests and physical outcomes, `swap.py` stages the recognized unmodified vendor standalone job, and `config.py` loads printer settings only for explicit network operations; its `[gui]` table holds credential-free GUI startup defaults. `suggest.py` reads slice metadata to offer advisory AMS Lite candidates in the GUI: it never assigns a slot itself, and never proposes one from the filament number alone. `gui.py` serves the loopback browser UI in `a1print/data/gui.html` and persists reservations and filament settings under `plates/gui/`; it shares the same preparation and queue code. Tests are in `tests/`, operational documentation is in `docs/`, and `config.example.toml` documents local configuration. Treat `plates/` as generated output; it is intentionally ignored. `models/` is also ignored because it holds local third-party works.

## Build, Test, and Development Commands

- `uv sync` creates or updates the virtual environment from `uv.lock`, including development dependencies.
- `uv run pytest` runs the complete offline test suite.
- `uv run pytest tests/test_queue.py -q` runs one focused test module.
- `uv build` creates source and wheel distributions through Hatchling.
- `uv run a1print --help` displays CLI options without contacting a printer.
- `uv run a1print-gui` opens local browser reservations; only explicit status/start/Swap actions contact the printer.
- `uv run a1swap verify export.gcode.3mf` validates an export without network access.
- `uv run a1print export.gcode.3mf` prepares and displays a queue without printer access. `--input-dir DIR` snapshots supported files in filename order. STL inputs need the three full slicer profiles; see README. Print inputs must have ordinary A1 end G-code with no embedded Swap; the queue uses the unmodified standalone vendor Swap. Add `--start` or `--swap-only` only when intentionally operating configured hardware. `--status` reads telemetry only.

## Coding Style & Naming Conventions

Target Python 3.11 or newer. Follow the existing PEP 8 style: four-space indentation, `snake_case` functions and modules, `PascalCase` classes, and uppercase constants. Keep type hints on public interfaces and use `pathlib.Path` for filesystem work. Prefer focused helpers and short docstrings that explain printer-specific behavior. No formatter or linter is currently configured; keep imports grouped as standard library, third party, then local modules.

## Testing Guidelines

Tests use pytest and follow `tests/test_<feature>.py` with `test_<behavior>` functions. Mock printer, FTPS, MQTT, and Bambu Studio interactions; the default suite must remain safe and network-free. Add regression coverage for input ordering, export verification, job completion correlation, and failure-stop behavior. There is no enforced coverage threshold, but new branches should have representative assertions.

`ams.py` normalizes read-only AMS Lite slot telemetry for CLI and GUI status. Keep unknown values distinct from empty slots and do not expose RFID or device identifiers. Status reads must never select a slot, change filament settings, or start printing.

`recovery.py` stores only the latest GUI queue's print/Swap outcomes and rebuilds reservations without starting hardware. Never automatically replay unknown outcomes. Preserve prepared archive hashes and explicit plate selections. `profiles.py` owns named local slicer settings, `preview.py` reads optional display metadata, and `diagnostics.py` supplies credential-free error messages. Repeated inputs share preparation only within one run; each physical submission still checks its archive hash.

## Commit & Pull Request Guidelines

History follows Conventional Commit-style subjects such as `feat: ...`, `fix(mqtt): ...`, and `chore: ...`. Keep commits small, imperative, and scoped when useful. Pull requests should explain behavior and safety impact, list verification commands, link relevant issues, and call out any untested hardware assumptions. Include logs or screenshots only when they clarify CLI output or real-printer validation.

## Security & Configuration

Keep the local `TL swap A1 kit/` out of commits and distributions; use its supplied standalone Swap archive unchanged. Never commit `config.toml`, `.env`, access codes, serial numbers, printer IPs, or generated `.gcode.3mf` files. Start from `config.example.toml`; environment overrides include `A1_HOST`, `A1_SERIAL`, and `A1_ACCESS_CODE`.

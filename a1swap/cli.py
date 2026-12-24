"""Command-line entry point for ``a1swap verify``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .verify import verify_file


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="a1swap",
        description="Read-only safety verification for Bambu Studio A1 TL-Swap G-code exports",
    )
    parser.add_argument("--version", action="version", version=f"a1swap {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    verify = commands.add_parser(
        "verify", help="verify one or more .gcode/.gcode.3mf exports"
    )
    verify.add_argument("files", nargs="+", type=Path, metavar="FILE")
    verify.add_argument("--macro", type=Path, metavar="FILE",
                        help="vendor 'G-code for TL swap A1.txt' (default: the local 'TL swap A1 kit/')")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command != "verify":
        return 2

    exit_code = 0
    for path in args.files:
        result = verify_file(path, macro_source=args.macro)
        if result.input_error is not None:
            print(f"{path}: ERROR: {result.input_error}")
            exit_code = max(exit_code, 2)
            continue
        for plate in result.plates:
            status = "PASS" if plate.ok else "FAIL"
            details = []
            if plate.printer_model:
                details.append(f"model={plate.printer_model}")
            if plate.nozzle:
                details.append(f"nozzle={plate.nozzle}")
            if plate.studio_version:
                details.append(f"studio={plate.studio_version}")
            suffix = f" ({', '.join(details)})" if details else ""
            print(f"{plate.source}: {status}{suffix}")
            for reason in plate.reasons:
                print(f"  - {reason}")
        if not result.ok:
            exit_code = max(exit_code, 1)
    return exit_code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

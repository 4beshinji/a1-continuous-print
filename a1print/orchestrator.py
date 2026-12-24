"""File or directory input -> local preparation -> optional continuous printing."""

from __future__ import annotations

import argparse
from contextlib import suppress
from dataclasses import replace
import math
import sys
import uuid
from pathlib import Path

from .config import load
from .events import EventLogger
from .filament import FilamentSettings, parse_mapping
from .queue import run_queue, validate_queue
from .slicer import collect_inputs, prepare
from .monitor import Monitor, MonitoringError, public_status
from .swap import default_swap_source, prepare_swap, run_swap


def duration(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("duration must be finite and greater than zero")
    return number


def copies(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("copies must be a whole number") from exc
    if not 1 <= number <= 100:
        raise argparse.ArgumentTypeError("copies must be between 1 and 100")
    return number


def plate_selection(value: str) -> list[str]:
    """Plate numbers such as 1,3 -> archive plate paths in ascending order."""
    parts = [part.strip() for part in value.split(",")]
    if any(not part.isascii() or not part.isdigit() or int(part) < 1 for part in parts):
        raise argparse.ArgumentTypeError("plates must be a comma-separated list of plate numbers, e.g. 1,3")
    numbers = [int(part) for part in parts]
    if len(set(numbers)) != len(numbers):
        raise argparse.ArgumentTypeError("each plate may be listed once; use --copies to repeat")
    return [f"Metadata/plate_{number}.gcode" for number in sorted(numbers)]


def emit(record: dict) -> None:
    event_logger(record)


event_logger = EventLogger()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prepare and sequentially print A1 TL-Swap jobs")
    parser.add_argument("files", nargs="*", type=Path, metavar="FILE")
    parser.add_argument("--input-dir", type=Path, help="snapshot .stl/.3mf files in filename order")
    parser.add_argument("--slicer", default="bambu-studio", help="Bambu Studio CLI executable")
    parser.add_argument("--machine", type=Path, help="full A1 machine JSON profile (ordinary end G-code by default)")
    parser.add_argument("--process", type=Path, help="full process JSON profile")
    parser.add_argument("--filament", type=Path, help="full filament JSON profile (single colour)")
    parser.add_argument("--ams-mapping", help="use AMS Lite: project filaments 1,2,... -> slots 0–3; -1 unused")
    parser.add_argument("--silent-file", type=Path, action="append", default=[], metavar="FILE",
                        help="print this input at Silent 50%%; other inputs at Standard 100%% (repeatable)")
    parser.add_argument("--copies", type=copies, default=1, metavar="N",
                        help="print each input N times in a row before the next input (default: 1)")
    parser.add_argument("--plates", type=plate_selection, metavar="N[,N...]",
                        help="print only these plate numbers from every input, in ascending order")
    parser.add_argument("--output-dir", type=Path, default=Path("plates"))
    parser.add_argument("--event-socket", type=Path,
                        help="send events to a local memory collector instead of stdout")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--timeout", type=duration, default=43200, help="seconds per print/current-job wait (default: 12h)")
    parser.add_argument("--between-seconds", type=duration, default=5, help="settle time between jobs")
    parser.add_argument("--start", action="store_true", help="upload and physically print the queue")
    parser.add_argument("--swap-job", type=Path, help="original vendor standalone Swap archive")
    parser.add_argument("--swap-timeout", type=duration, default=600)
    parser.add_argument("--swap-after-last", action="store_true")
    parser.add_argument("--wait-current", action="store_true", help="adopt an active print before starting")
    parser.add_argument("--current-swap", choices=("none", "embedded"), help="declare current print's end behavior")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--status", action="store_true", help="read printer state only")
    actions.add_argument("--swap-only", action="store_true", help="physically run Swap without a print queue")
    args = parser.parse_args(argv)
    global event_logger
    event_logger = EventLogger(event_socket=args.event_socket)
    printer = None
    network_phase = False
    try:
        filament_settings = FilamentSettings(args.ams_mapping is not None,
            parse_mapping(args.ams_mapping) if args.ams_mapping is not None else ())
        if args.status and (args.start or args.swap_only or args.wait_current or args.files or args.input_dir):
            raise ValueError("--status is a separate read-only operation")
        if args.swap_only and args.wait_current and args.current_swap != "none":
            raise ValueError("--swap-only --wait-current requires --current-swap none")
        if args.swap_only and (args.start or args.files or args.input_dir or args.swap_after_last):
            raise ValueError("--swap-only does not accept print inputs or --start")
        if args.wait_current and not (args.start or args.swap_only):
            raise ValueError("--wait-current requires --start or --swap-only")
        if args.current_swap is not None and not args.wait_current:
            raise ValueError("--current-swap requires --wait-current")
        run_id = uuid.uuid4().hex
        output = args.output_dir.resolve() / run_id
        jobs = []
        swap_job = None
        if args.silent_file and (args.status or args.swap_only):
            raise ValueError("--silent-file requires print inputs")
        if (args.copies != 1 or args.plates) and (args.status or args.swap_only):
            raise ValueError("--copies and --plates require print inputs")
        if not args.status:
            if not args.swap_only:
                sources = collect_inputs(args.files, args.input_dir)
                silent_files = {p.resolve() for p in args.silent_file}
                if not silent_files.issubset(sources):
                    raise ValueError("each --silent-file must be one of the queue inputs")
                # Repeats share one preparation; every physical submission is still hashed.
                sources = [source for source in sources for _ in range(args.copies)]
                if len(sources) > 1000:
                    raise ValueError("the queue is limited to 1000 input repetitions")
                jobs = prepare(sources, output, executable=args.slicer, machine=args.machine,
                               process=args.process, filament=args.filament,
                               filament_settings=filament_settings,
                               source_plates=[list(args.plates) for _ in sources] if args.plates else None)
                if silent_files:
                    jobs = [replace(j, speed_percent=50 if j.source in silent_files else 100)
                            for j in jobs]
            source = args.swap_job or default_swap_source()
            if source is not None:
                swap_job = prepare_swap(source, output / "standalone-swap")
            if args.swap_only and swap_job is None:
                raise ValueError("--swap-only requires the vendor Swap archive")
            if args.start or (args.swap_only and args.wait_current):
                validate_queue(jobs, swap_job=swap_job,
                               wait_current=args.wait_current, current_swap=args.current_swap,
                               swap_after_last=args.swap_after_last)
            emit({"event": "prepared", "output_dir": str(output),
                  "swap_ready": swap_job is not None, "jobs": [
                      {"source": str(j.source), "archive": str(j.archive), "plate": j.plate,
                       "use_ams": j.use_ams, "ams_mapping": j.ams_mapping,
                       "speed_percent": j.speed_percent}
                      for j in jobs]})
        if args.start or args.status or args.swap_only:
            from .mqtt import Printer

            network_phase = True
            printer = Printer(load(args.config))
            printer.connect()
            if args.status:
                emit({"event": "status", "status": public_status(Monitor(printer).snapshot(include_ams=True))})
            elif args.swap_only and not args.wait_current:
                run_swap(swap_job, printer, run_id, timeout=args.swap_timeout, emit=emit)
            else:
                run_queue(jobs, printer, run_id, timeout=args.timeout,
                          between_seconds=args.between_seconds, emit=emit,
                          swap_job=swap_job,
                          wait_current=args.wait_current, current_swap=args.current_swap,
                          swap_after_last=args.swap_after_last, swap_timeout=args.swap_timeout)
        return 0
    except KeyboardInterrupt:
        emit({"event": "stopped", "reason": "interrupted; no further jobs will start"})
        return 130
    except Exception as exc:
        # Network exceptions may contain a host or device identifier.
        reason = str(exc) if not network_phase or isinstance(exc, MonitoringError) else type(exc).__name__
        record = {"event": "error", "reason": reason}
        if isinstance(exc, MonitoringError):
            record["status"] = exc.status
        emit(record)
        return 1
    finally:
        if printer is not None:
            with suppress(Exception):
                printer.disconnect()
        event_logger.close()


if __name__ == "__main__":
    sys.exit(main())

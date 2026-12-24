"""Prepare immutable queue copies and validate every sliced plate."""

from __future__ import annotations

import os
import subprocess
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path

from a1swap.verify import verify_file

from .archive import sha256
from .filament import check_slice_filaments, FilamentSettings, read_filament_usage, validate_usage
from .preview import plate_preview


@dataclass(frozen=True)
class Job:
    source: Path
    archive: Path
    plate: str
    kind: str = "print"
    sha256: str = ""
    use_ams: bool = False
    ams_mapping: tuple[int, ...] = ()
    filament_usage: tuple[float, ...] = ()
    speed_percent: int | None = None
    estimated_seconds: int | None = None
    thumbnail: str | None = None
    input_index: int = 0
    data_id: str | None = None
    request_id: str | None = None
    unit_id: str | None = None
    copy_index: int = 1


def collect_inputs(files: list[Path], input_dir: Path | None) -> list[Path]:
    """Use argument order or a single, nonrecursive directory snapshot."""
    if bool(files) == (input_dir is not None):
        raise ValueError("provide files OR --input-dir")
    if input_dir is not None:
        if not input_dir.is_dir():
            raise ValueError(f"not an input directory: {input_dir}")
        files = sorted((p for p in input_dir.iterdir()
                        if p.is_file() and p.suffix.lower() in {".stl", ".3mf"}),
                       key=lambda p: p.name)
    if not files:
        raise ValueError("no .stl or .3mf inputs found")
    for path in files:
        if not path.is_file() or path.suffix.lower() not in {".stl", ".3mf"}:
            raise ValueError(f"input must be an existing .stl or .3mf file: {path}")
    return [p.resolve() for p in files]


def prepare(
    sources: list[Path], output_dir: Path, *, executable: str,
    machine: Path | None = None, process: Path | None = None,
    filament: Path | None = None,
    filament_settings: FilamentSettings = FilamentSettings(),
    source_settings: list[FilamentSettings] | None = None,
    source_plates: list[list[str] | None] | None = None,
) -> list[Job]:
    """Slice CAD inputs, or copy already-sliced 3MFs, before any printer access."""
    profiles = (machine, process, filament)
    if any(profiles) and not all(profiles):
        raise ValueError("--machine, --process and --filament must be provided together")
    for profile in profiles:
        if profile is not None and (not profile.is_file() or ";" in str(profile)):
            raise ValueError(f"invalid profile path: {profile}")
    if any(p.suffix.lower() == ".stl" for p in sources) and not all(profiles):
        raise ValueError("STL requires --machine, --process and --filament profiles")

    settings_list = source_settings if source_settings is not None else [filament_settings] * len(sources)
    if len(settings_list) != len(sources) or any(not isinstance(s, FilamentSettings) for s in settings_list):
        raise ValueError("one filament setting is required per input")
    selections = source_plates if source_plates is not None else [None] * len(sources)
    if len(selections) != len(sources) or any(p is not None and (not isinstance(p, list) or not p or
                                            any(not isinstance(name, str) for name in p)) for p in selections):
        raise ValueError("invalid plate selection")
    ams_sources = {source.resolve() for source, settings in zip(sources, settings_list) if settings.use_ams}
    prepared: dict[Path, list[Job]] = {}
    jobs: list[Job] = []

    def assigned(plates: list[Job], index: int, source: Path, settings: FilamentSettings) -> list[Job]:
        selection = selections[index - 1]
        if selection is not None:
            by_name = {job.plate: job for job in plates}
            if any(name not in by_name for name in selection):
                raise ValueError("selected plate is missing from archive")
            plates = [by_name[name] for name in selection]
        return [replace(job, source=source, input_index=index, use_ams=settings.use_ams,
                        ams_mapping=settings.mapping_for(job.filament_usage)) for job in plates]

    for index, (source, settings) in enumerate(zip(sources, settings_list), 1):
        key = source.resolve()
        if key in prepared:
            jobs.extend(assigned(prepared[key], index, source, settings))
            continue
        folder = output_dir / f"{index:04d}"
        folder.mkdir(parents=True, exist_ok=False)
        # Copy first: a producer editing the source later cannot change queued data.
        snapshot = folder / f"input{source.suffix.lower()}"
        snapshot.write_bytes(source.read_bytes())
        archive = folder / "job.gcode.3mf"
        sliced = source.name.lower().endswith(".gcode.3mf")
        if snapshot.suffix == ".3mf":
            with zipfile.ZipFile(snapshot) as zf:
                sliced = sliced or any(
                    name.startswith("Metadata/plate_") and name.endswith(".gcode")
                    for name in zf.namelist()
                )
        if sliced:
            snapshot.replace(archive)
        else:
            command = [executable, "--slice", "0", "--outputdir", str(folder),
                       "--export-3mf", archive.name]
            if all(profiles):
                command += ["--load-settings", f"{machine.resolve()};{process.resolve()}",
                            "--load-filaments", str(filament.resolve())]
            if snapshot.suffix == ".stl":
                # Keep the CAD's intended orientation; only place it on the bed.
                command += ["--arrange", "1"]
            command.append(str(snapshot))
            env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
            with (folder / "slicer.log").open("w", encoding="utf-8") as log:
                subprocess.run(command, check=True, timeout=1800, env=env,
                               stdout=log, stderr=subprocess.STDOUT)

        result = verify_file(archive, require_swap=False)
        if not result.ok:
            reasons = result.input_error or "; ".join(
                reason for plate in result.plates for reason in plate.reasons)
            raise ValueError(f"{source.name}: {reasons}")
        digest = sha256(archive)
        plates = []
        with zipfile.ZipFile(archive) as zf:
            for plate in result.plates:
                text = zf.read(plate.source.rsplit("!", 1)[1]).decode("utf-8-sig")
                try:
                    usages = read_filament_usage(text)
                except ValueError as exc:
                    raise ValueError(f"{source.name}: {exc}") from exc
                usage = usages[0]
                if any(len(values) != len(usage) or tuple(v > 0 for v in values) !=
                       tuple(v > 0 for v in usage) for values in usages[1:]):
                    raise ValueError(f"{source.name}: conflicting filament usage metadata")
                for values in usages:
                    validate_usage(values)
                if key in ams_sources:
                    check_slice_filaments(zf, plate.source.rsplit("!", 1)[1], usage)
                plate_path = plate.source.rsplit("!", 1)[1]
                seconds, thumbnail = plate_preview(zf, plate_path, text)
                plates.append(Job(source, archive, plate_path,
                                sha256=digest,
                                filament_usage=usage, estimated_seconds=seconds,
                                thumbnail=thumbnail, input_index=index))
        prepared[key] = plates
        jobs.extend(assigned(plates, index, source, settings))
    return jobs

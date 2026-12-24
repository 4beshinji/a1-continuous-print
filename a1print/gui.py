"""Loopback browser UI for saved reservations and explicit queue starts."""

from __future__ import annotations

import argparse
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import shutil
import sqlite3
import threading
from urllib.parse import parse_qs, urlsplit
import uuid
import webbrowser

from .config import load, load_gui_defaults
from .diagnostics import diagnose
from .filament import FilamentSettings, parse_mapping
from .orchestrator import duration
from .monitor import Monitor, QueueStopped, public_status
from .archive import MAX_ARCHIVE, sha256
from .queue import run_queue, validate_queue
from .profiles import Profiles
from .recovery import load_history, public_history, remaining_entries, save_json
from .slicer import Job, prepare
from .speed import speed_level
from .suggest import read_project_filaments, review_assignment, suggest_mapping
from .swap import default_swap_source, prepare_swap, run_swap
from .watch import FolderWatcher, WatchLedger
from .requests import unit_identity

BUSY = {"preparing", "printing", "stopping", "checking", "watching", "swapping"}


@dataclass(frozen=True)
class Options:
    output: Path = Path("plates/gui")
    config: Path = Path("config.toml")
    slicer: str | None = None
    machine: Path | None = None
    process: Path | None = None
    filament: Path | None = None
    timeout: float = 43200
    between_seconds: float = 5
    swap_job: Path | None = None
    swap_timeout: float = 600
    ams_mapping: tuple[int, ...] | None = None
    watch_dirs: tuple[Path, ...] = ()


class Reservations:
    """Keep queue edits separate from immutable prepared print data."""

    def __init__(self, options: Options):
        self.options = options
        self.root = options.output.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.worker: threading.Thread | None = None
        self.entries: list[dict] = []
        self.jobs: list[Job] = []
        self.job_states: list[str] = []
        self.phase = "draft"
        self.message = "ファイルを追加して印刷を予約してください。"
        self.run_id = ""
        self.swap_job: Job | None = None
        self.swap_name = ""
        self.swap_state = "missing"
        self.printer_status: dict = {}
        self.status_updated_at: str | None = None
        self.ams_updated_at: str | None = None
        self.operation: str | None = None
        self.diagnostic: dict | None = None
        self.profiles = Profiles(self.root)
        self.filament_info: dict[tuple, dict] = {}
        self.history = load_history(self.root)
        self.watch_ledger = WatchLedger(self.root, self.history) if (options.watch_dirs or
            (self.root / "queue.sqlite3").exists() or (self.root / "queue-ledger.json").exists()) else None
        self.watcher: FolderWatcher | None = None
        self.filament_settings = FilamentSettings(options.ams_mapping is not None,
                                                   options.ams_mapping or ())
        saved_filament = self.root / "filament.json"
        if options.ams_mapping is None and saved_filament.exists():
            saved = json.loads(saved_filament.read_text(encoding="utf-8"))
            if not isinstance(saved, dict) or not isinstance(saved.get("mapping"), list):
                raise ValueError("invalid saved filament settings")
            self.filament_settings = FilamentSettings(saved["use_ams"], tuple(saved["mapping"]))
        saved = self.root / "reservations.json"
        if saved.exists():
            entries = json.loads(saved.read_text(encoding="utf-8"))
            if not isinstance(entries, list):
                raise ValueError("invalid saved reservations")
            for entry in entries:
                source = (self.root / entry["source"]).resolve()
                if not source.is_relative_to(self.root / "inputs") or not source.is_file():
                    raise ValueError("saved reservation input is missing or outside inputs")
                if type(entry["copies"]) is not int or not 1 <= entry["copies"] <= 100:
                    raise ValueError("invalid saved copy count")
                self._entry_settings(entry)
            self.entries = entries
            if any(e.get("data_id") for e in entries) and self.watch_ledger is None:
                raise ValueError("監視台帳が見つかりません。バックアップを復元してください。")
            if self.watch_ledger:
                for entry in entries:
                    if entry.get("data_id"):
                        self.watch_ledger.get(entry["data_id"])
                        if not entry.get("request_id"):
                            raise ValueError("保存済みの印刷依頼IDが不足しています。")
                        request = self.watch_ledger.request(entry["request_id"])
                        if request["data_id"] != entry["data_id"]:
                            raise ValueError("保存済みの印刷依頼とデータが一致しません。")
                        self.watch_ledger.queued(entry["request_id"])
                finished = {request["id"] for record in self.watch_ledger.records()
                            for request in record["requests"] if request["state"] == "finished"}
                pending = [e for e in entries if e.get("request_id") not in finished]
                if pending != entries:
                    self._save(pending)
                    self.entries = pending
            if entries:
                self.message = "保存済みの予約を復元しました。検証してから開始してください。"

        saved_swap = self.root / "swap.json"
        source = options.swap_job
        name = None
        if source is None and saved_swap.exists():
            saved = json.loads(saved_swap.read_text(encoding="utf-8"))
            source = (self.root / saved["source"]).resolve()
            if not source.is_relative_to(self.root / "swap"):
                raise ValueError("saved Swap is outside managed storage")
            name = saved["name"]
        source = source or default_swap_source()
        if source is not None:
            self._install_swap(source, name=name)
        if options.watch_dirs:
            self.watcher = FolderWatcher(self, options.watch_dirs)

    def _install_swap(self, source: Path, *, name: str | None = None) -> None:
        job = prepare_swap(source, self.root / "swap")
        name = name or source.name
        save_json(self.root / "swap.json", {"source": str(job.archive.relative_to(self.root)),
                                            "name": name})
        self.swap_job, self.swap_name, self.swap_state = job, name, "ready"

    def set_swap(self, source: Path) -> None:
        with self.lock:
            self._editable()
            self._install_swap(source)
            self.message = "公式の単独Swapファイルを登録しました。"

    def _editable(self) -> None:
        if self.phase in BUSY:
            raise ValueError("処理中は予約を編集できません。")

    def _save(self, entries: list[dict]) -> None:
        save_json(self.root / "reservations.json", entries)

    def _invalidate(self) -> None:
        self.jobs = []
        self.job_states = []
        self.phase = "draft"
        self.diagnostic = None
        self.message = "予約を保存しました。検証してから開始してください。"

    def _entry_settings(self, entry: dict) -> FilamentSettings:
        speed = entry.get("speed_percent")
        if speed is not None:
            speed_level(speed)
        settings = entry.get("filament")
        if settings is None:
            return self.filament_settings
        if (not isinstance(settings, dict) or not isinstance(settings.get("mapping"), list)
                or len(settings["mapping"]) > 256):
            raise ValueError("invalid reservation filament settings")
        return FilamentSettings(settings.get("use_ams"), tuple(settings["mapping"]))

    def _entry_advice(self, entry: dict) -> dict:
        """Display-only material facts and AMS candidates; applying them is a user edit."""
        key = (entry["source"], tuple(entry.get("plates") or ()))
        info = self.filament_info.get(key)
        if info is None:
            info = self.filament_info[key] = read_project_filaments(self.root / entry["source"], entry.get("plates"))
        slots = self.printer_status.get("ams_slots")
        settings = self._entry_settings(entry)
        unassigned, warnings = review_assignment(info, settings.use_ams, settings.mapping, slots)
        return {"sliced": info["sliced"], "filaments": info["filaments"],
                "suggestion": suggest_mapping(info["filaments"], slots),
                "unassigned": unassigned, "filament_warnings": warnings}

    def _slicer_options(self) -> dict:
        selected = self.profiles.selected() or {}
        explicit_profiles = any((self.options.machine, self.options.process, self.options.filament))
        return {"executable": self.options.slicer or selected.get("executable", "bambu-studio"),
                **{key: getattr(self.options, key) if explicit_profiles else
                   Path(selected[key]) if selected.get(key) else None
                   for key in ("machine", "process", "filament")}}

    def set_profile(self, profile: dict | None = None, *, selected: str | None = None) -> None:
        with self.lock:
            self._editable()
            if profile is not None:
                self.profiles.save(profile)
            else:
                self.profiles.select(selected)
            self._invalidate()

    def requeue_remaining(self, unknown_indices: list[int]) -> None:
        with self.lock:
            self._editable()
            if not self.history:
                raise ValueError("保存された実行結果がありません。")
            entries = remaining_entries(self.root, self.history, unknown_indices)
            self._save(entries)
            if self.watch_ledger:
                self.watch_ledger.requeue(entries)
            self.entries = entries
            self._invalidate()
            self.history = {**self.history, "requeued": True}
            save_json(self.root / "recovery.json", self.history)
            self.message = "残りのプレートを予約しました。プレートの装填状態を確認し、準備・検証してください。"

    def _watch_source(self, record: dict) -> Path:
        source = (self.root / record["snapshot"]).resolve()
        if not source.is_relative_to(self.root / "inputs"):
            raise ValueError("印刷データが管理外の保存先を参照しています。")
        if not source.exists() and record.get("archived"):
            archived = Path(record["archived"]).resolve()
            printed = (Path(record["watch_root"]) / "printed").resolve()
            if not archived.is_relative_to(printed) or not archived.is_file() or sha256(archived) != record["sha256"]:
                raise ValueError("印刷済みの保存データが見つからないか変更されています。")
            source.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(archived, source)
        if not source.is_file() or sha256(source) != record["sha256"]:
            raise ValueError("保存済みの印刷データが見つからないか変更されています。")
        return source

    def add_watch_request(self, identity: str) -> bool:
        """Reserve one request; the data's previous completion does not block a new request."""
        with self.lock:
            if self.watch_ledger is None:
                raise ValueError("folder watch is not configured")
            request = self.watch_ledger.request(identity)
            if any(e.get("request_id") == identity for e in self.entries):
                self.watch_ledger.queued(identity)
                return True
            if request["state"] not in {"captured", "draft"} or self.phase in BUSY:
                return False
            if len(self.entries) >= 100 or sum(e["copies"] for e in self.entries) + request["copies"] > 1000:
                raise ValueError("予約が上限に達しています。")
            record = self.watch_ledger.get(request["data_id"])
            source = self._watch_source(record)
            entry = {"id": uuid.uuid4().hex, "data_id": record["id"], "request_id": identity,
                     "source": str(source.relative_to(self.root)), "copies": request["copies"],
                     "sha256": record["sha256"], "plates": request["selection"]}
            updated = [*self.entries, entry]
            self._save(updated)
            self.entries = updated
            self.watch_ledger.queued(identity)
            self._invalidate()
            self.message = "印刷依頼を予約へ追加しました。供給元を確認して準備・検証してください。"
            return True

    def reprint(self, identity: str, copies: int, plates: list[str] | None = None) -> None:
        with self.lock:
            self._editable()
            if self.watch_ledger is None:
                raise ValueError("保存済みの印刷データがありません。")
            self._watch_source(self.watch_ledger.get(identity))
            request_id = self.watch_ledger.create_request(identity, copies, plates)
            try:
                if not self.add_watch_request(request_id):
                    raise ValueError("印刷依頼を追加できません。")
            except Exception:
                self.watch_ledger.discard_draft(request_id)
                raise

    def set_filament(self, use_ams: bool, mapping: list[int]) -> None:
        with self.lock:
            self._editable()
            if not isinstance(mapping, list) or len(mapping) > 256:
                raise ValueError("invalid AMS mapping")
            settings = FilamentSettings(use_ams, tuple(mapping))
            if settings == self.filament_settings:
                return
            save_json(self.root / "filament.json", {"use_ams": use_ams, "mapping": mapping})
            self.filament_settings = settings
            self._invalidate()
            self.message = "フィラメント設定を保存しました。再度、準備・検証してください。"

    def add(self, source: Path) -> None:
        with self.lock:
            self._editable()
            if len(self.entries) >= 100:
                raise ValueError("予約は100件までです。")
            if sum(e["copies"] for e in self.entries) >= 1000:
                raise ValueError("合計印刷回数は1000までです。")
            updated = [*self.entries, {"id": uuid.uuid4().hex,
                                      "source": str(source.relative_to(self.root)), "copies": 1}]
            self._save(updated)
            self.entries = updated
            self._invalidate()

    def edit(self, entries: list[dict]) -> None:
        with self.lock:
            self._editable()
            if not isinstance(entries, list):
                raise ValueError("invalid reservations")
            existing = {e["id"]: e for e in self.entries}
            updated = []
            seen = set()
            for entry in entries:
                identity, copies = entry["id"], entry["copies"]
                if identity not in existing or identity in seen:
                    raise ValueError("invalid reservation ID")
                if type(copies) is not int or not 1 <= copies <= 100:
                    raise ValueError("印刷回数は1〜100で指定してください。")
                seen.add(identity)
                item = {**existing[identity], "copies": copies}
                for key in ("speed_percent", "filament"):
                    if key in entry:
                        item[key] = entry[key]
                self._entry_settings(item)
                updated.append(item)
            if sum(e["copies"] for e in updated) > 1000:
                raise ValueError("合計印刷回数は1000までです。")
            if self.watch_ledger:
                self.watch_ledger.sync_entries(self.entries, updated, self._save)
            else:
                self._save(updated)
            self.entries = updated
            self._invalidate()

    def snapshot(self) -> dict:
        with self.lock:
            previews = {}
            for index, job in enumerate(self.jobs, 1):
                if job.thumbnail:
                    previews.setdefault((job.archive, job.plate),
                                        f"/api/thumbnail?run={self.run_id}&index={index}")
            return {"phase": self.phase, "message": self.message, "diagnostic": self.diagnostic,
                    "run_id": self.run_id,
                    "entries": [{"id": e["id"], "name": Path(e["source"]).name,
                                 "copies": e["copies"], "speed_percent": e.get("speed_percent"),
                                 "filament": e.get("filament"), "plates": e.get("plates"),
                                 "data_id": e.get("data_id"),
                                 "request_id": e.get("request_id"), "unit_ids": e.get("unit_ids"),
                                 "copy_editable": self._copy_editable(e), **self._entry_advice(e)}
                                for e in self.entries],
                    "jobs": [{"index": i, "name": j.source.name, "plate": j.plate,
                              "state": state, "use_ams": j.use_ams,
                              "ams_mapping": j.ams_mapping, "filament_usage": j.filament_usage,
                              "speed_percent": j.speed_percent, "estimated_seconds": j.estimated_seconds,
                              "request_id": j.request_id, "copy_index": j.copy_index,
                              "thumbnail": previews.get((j.archive, j.plate))}
                             for i, (j, state) in enumerate(zip(self.jobs, self.job_states), 1)],
                    "swap": {"name": self.swap_name, "state": self.swap_state},
                    "printer_status": self.printer_status, "operation": self.operation,
                    "status_updated_at": self.status_updated_at,
                    "ams_updated_at": self.ams_updated_at,
                    "filament_settings": {"use_ams": self.filament_settings.use_ams,
                                          "mapping": self.filament_settings.mapping},
                    "profiles": all(self._slicer_options()[k] for k in ("machine", "process", "filament")),
                    "slicer_profiles": self.profiles.data,
                    "profile_override": bool(self.options.slicer or any((self.options.machine, self.options.process, self.options.filament))),
                    "recovery": public_history(self.history),
                    "folder_watch": {"folders": [str(p) for p in self.watcher.folders] if self.watcher else [],
                                     "error": self.watcher.error if self.watcher else None,
                                     "data": self.watch_ledger.records() if self.watch_ledger else []},
                    "between_seconds": self.options.between_seconds}

    def _copy_editable(self, entry: dict) -> bool:
        if not entry.get("data_id"):
            return True
        if entry.get("unit_ids"):
            return False
        request = self.watch_ledger.request(entry["request_id"])
        return request["state"] == "queued" and all(u["state"] == "waiting" and u["attempt"] is None
                                                   for u in request["units"])

    def _launch(self, target) -> None:
        self.worker = threading.Thread(target=target, daemon=True)
        self.worker.start()

    def prepare(self) -> None:
        with self.lock:
            self._editable()
            if not self.entries:
                raise ValueError("印刷するファイルを追加してください。")
            sources = [self.root / e["source"] for e in self.entries]
            self._invalidate()
            self.phase = "preparing"
            self.message = "すべてのプレートを準備・検証しています。"
            self.run_id = uuid.uuid4().hex
            self._launch(lambda: self._prepare(sources))

    def _prepare(self, sources: list[Path]) -> None:
        try:
            for entry, source in zip(self.entries, sources):
                if entry.get("sha256") and sha256(source) != entry["sha256"]:
                    raise ValueError("再予約した印刷データが変更されています。元の入力から検証してください。")
            prepared = prepare(sources, self.root / "runs" / self.run_id,
                               **self._slicer_options(),
                               source_settings=[self._entry_settings(e) for e in self.entries],
                               source_plates=[e.get("plates") for e in self.entries])
            jobs = []
            has_speed = any(e.get("speed_percent") is not None for e in self.entries)
            for index, entry in enumerate(self.entries, 1):
                plates = [j for j in prepared if j.input_index == index]
                if entry.get("sha256") and any(j.sha256 != entry["sha256"] for j in plates):
                    raise ValueError("再予約した印刷データが準備中に変更されました。元の入力から検証してください。")
                speed = entry.get("speed_percent") or (100 if has_speed else None)
                request_id = entry.get("request_id")
                request = self.watch_ledger.request(request_id) if entry.get("data_id") else None
                units = {u["id"]: u for u in request["units"]} if request else {}
                selected_units = entry.get("unit_ids")
                if selected_units is not None and (entry["copies"] != 1 or len(selected_units) != len(plates)):
                    raise ValueError("残りの印刷依頼の実行選択が一致しません。")
                for copy_index in range(1, entry["copies"] + 1):
                    for position, job in enumerate(plates):
                        unit_id = None
                        number = copy_index
                        if request:
                            unit_id = selected_units[position] if selected_units is not None else unit_identity(request_id, copy_index, job.plate)
                            unit = units.get(unit_id)
                            if unit is None or unit["plate"] != job.plate or request["data_id"] != entry["data_id"]:
                                raise ValueError("印刷依頼とプレートの実行選択が一致しません。")
                            number = unit["copy_index"]
                        jobs.append(replace(job, speed_percent=speed, data_id=entry.get("data_id"),
                                            request_id=request_id, unit_id=unit_id, copy_index=number))
            if not jobs:
                raise ValueError("no printable plates")
            with self.lock:
                self.jobs = jobs
                self.job_states = ["waiting"] * len(jobs)
                self.phase = "ready"
                self.message = f"{len(jobs)}プレートの検証に合格しました。印刷開始できます。"
        except Exception as exc:
            with self.lock:
                self.phase = "error"
                self.message = str(exc)
                self.diagnostic = diagnose(exc, "prepare")

    def _confirm(self, confirmed: bool) -> None:
        if confirmed is not True:
            raise ValueError("TL-Swapの設置と空プレートの補充・開始条件を確認してください。")

    def start(self, confirmed: bool, *, wait_current: bool = False,
              current_swap: str | None = None, swap_after_last: bool = False) -> None:
        with self.lock:
            self._confirm(confirmed)
            if self.phase != "ready" or not self.jobs:
                raise ValueError("全プレートの検証に合格してから開始してください。")
            validate_queue(self.jobs, swap_job=self.swap_job,
                           wait_current=wait_current, current_swap=current_swap,
                           swap_after_last=swap_after_last)
            self._begin("queue", wait_current=wait_current, current_swap=current_swap,
                        swap_after_last=swap_after_last)

    def read_status(self) -> None:
        with self.lock:
            self._editable()
            self._begin("status")

    def swap_now(self, confirmed: bool, *, wait_current: bool = False,
                 current_swap: str | None = None) -> None:
        with self.lock:
            self._editable()
            self._confirm(confirmed)
            if self.swap_job is None:
                raise ValueError("公式の単独Swapファイルを登録してください。")
            if wait_current:
                if current_swap != "none":
                    raise ValueError("現在の印刷にSwapが含まれないことを確認してください。")
                validate_queue([], swap_job=self.swap_job,
                               wait_current=True, current_swap=current_swap, swap_after_last=False)
            self._begin("swap", wait_current=wait_current, current_swap=current_swap)

    def _begin(self, operation: str, **kwargs) -> None:
        previous = self.phase
        if operation == "queue":
            history = {"version": 2, "run_id": self.run_id, "phase": "running",
                       "swaps": [], "jobs": [
                           {"name": j.source.name, "archive": str(j.archive.relative_to(self.root)),
                            "plate": j.plate, "sha256": j.sha256, "use_ams": j.use_ams,
                            "ams_mapping": list(j.ams_mapping), "speed_percent": j.speed_percent,
                            "data_id": j.data_id, "request_id": j.request_id,
                            "unit_id": j.unit_id, "copy_index": j.copy_index,
                            "state": "waiting"} for j in self.jobs]}
            if self.watch_ledger:
                self.watch_ledger.reserve(self.jobs, self.run_id)
            try:
                save_json(self.root / "recovery.json", history)
            except Exception:
                if self.watch_ledger:
                    self.watch_ledger.end_attempt(self.run_id)
                raise
            self.history = history
        self.diagnostic = None
        self.stop.clear()
        self.operation = operation
        if operation == "status":
            self.phase = "checking"
        elif kwargs.get("wait_current"):
            self.phase = "watching"
        else:
            self.phase = "swapping" if operation == "swap" else "printing"
        self.message = "プリンタに接続しています。"
        self._launch(lambda: self._execute(operation, previous, **kwargs))

    def request_stop(self) -> None:
        with self.lock:
            if self.phase not in {"printing", "watching", "swapping", "stopping"}:
                raise ValueError("実行中のキューがありません。")
            self.stop.set()
            self.phase = "stopping"
            self.message = "以降の投入とSwapを停止します。実機の動作はキャンセルしません。"

    def _status(self, state: dict) -> None:
        """Store already-filtered telemetry; preserve slots across unrelated deltas."""
        previous_slots = self.printer_status.get("ams_slots")
        self.printer_status = dict(state)
        self.status_updated_at = datetime.now(timezone.utc).isoformat()
        if "ams_slots" in state:
            self.ams_updated_at = self.status_updated_at
        elif previous_slots is not None:
            self.printer_status["ams_slots"] = previous_slots

    def _event(self, event: dict) -> None:
        with self.lock:
            kind = event["event"]
            if "status" in event:
                self._status(event["status"])
            if kind in {"starting", "finished"}:
                index = event["index"] - 1
                self.job_states[index] = "printing" if kind == "starting" else "finished"
                if not self.stop.is_set():
                    self.phase = "printing"
                    self.message = f'{index + 1}/{len(self.jobs)}プレート: ' + ("印刷中" if kind == "starting" else "完了")
            elif kind == "waiting_current" and not self.stop.is_set():
                self.phase, self.message = "watching", "現在の印刷の正常終了を待っています。"
            elif kind == "swap_starting":
                self.swap_state = "swapping"
                if not self.stop.is_set():
                    self.phase, self.message = "swapping", "公式の単独Swapを実行しています。"
            elif kind == "swap_finished":
                self.swap_state = "finished"
                if not self.stop.is_set():
                    self.message = "Swapジョブの正常終了を確認しました。"
            if self.operation == "queue" and self.history is not None:
                if kind in {"starting", "finished"}:
                    self.history["jobs"][event["index"] - 1]["state"] = self.job_states[event["index"] - 1]
                elif kind == "swap_starting":
                    self.history["swaps"].append({"after_print": sum(s == "finished" for s in self.job_states),
                                                  "state": "unknown"})
                elif kind == "swap_finished":
                    self.history["swaps"][-1]["state"] = "finished"
                if kind in {"starting", "finished", "swap_starting", "swap_finished"}:
                    save_json(self.root / "recovery.json", self.history)
                if kind in {"starting", "finished"} and self.watch_ledger:
                    job = self.jobs[event["index"] - 1]
                    if job.data_id:
                        self.watch_ledger.outcome(job.unit_id,
                                                  "running" if kind == "starting" else "finished", self.run_id)

    def _execute(self, operation: str, previous: str, **kwargs) -> None:
        printer = None
        phase, message = "done", "すべての処理が完了しました。"
        stage = "configuration"
        try:
            from .mqtt import Printer

            if self.stop.is_set():
                raise QueueStopped()
            printer = Printer(load(self.options.config))
            stage = "connect"
            printer.connect()
            stage = "operation"
            if operation == "status":
                state = Monitor(printer).snapshot(stop=self.stop, include_ams=True)
                with self.lock:
                    status = public_status(state)
                    status.setdefault("ams_slots", None)
                    self._status(status)
                phase, message = previous, "プリンタの最新状態を取得しました。"
            elif operation == "swap" and not kwargs.get("wait_current"):
                run_swap(self.swap_job, printer, uuid.uuid4().hex,
                         timeout=self.options.swap_timeout, stop=self.stop, emit=self._event)
                if previous == "ready":
                    phase = "ready"
            else:
                run_queue(self.jobs if operation == "queue" else [], printer,
                          self.run_id if operation == "queue" else uuid.uuid4().hex, timeout=self.options.timeout,
                          between_seconds=self.options.between_seconds, emit=self._event,
                          stop=self.stop, swap_job=self.swap_job,
                          swap_timeout=self.options.swap_timeout, **kwargs)
                if operation == "swap" and previous == "ready":
                    phase = "ready"
            if self.stop.is_set():
                raise QueueStopped()
        except QueueStopped:
            phase, message = "stopped", "以降のジョブ投入とSwapを停止しました。"
        except Exception as exc:
            phase = previous if operation == "status" else "error"
            self.diagnostic = diagnose(exc, stage)
            message = self.diagnostic["message"]
        finally:
            if printer is not None:
                with suppress(Exception):
                    printer.disconnect()
            with self.lock:
                if phase == "error":
                    self.job_states = ["error" if s == "printing" else s for s in self.job_states]
                    if self.swap_state == "swapping":
                        self.swap_state = "error"
                self.phase, self.message, self.operation = phase, message, None
                if operation == "queue" and self.history is not None:
                    self.history["phase"] = phase
                    for record, state in zip(self.history["jobs"], self.job_states):
                        record["state"] = state
                    try:
                        save_json(self.root / "recovery.json", self.history)
                        if self.watch_ledger:
                            self.watch_ledger.end_attempt(self.run_id)
                            finished = {request["id"] for record in self.watch_ledger.records()
                                        for request in record["requests"] if request["state"] == "finished"}
                            updated = [e for e in self.entries if e.get("request_id") not in finished]
                            if updated != self.entries:
                                self._save(updated)
                                self.entries = updated
                    except (OSError, ValueError, sqlite3.Error):
                        self.diagnostic = {"code": "history_save_failed", "message": "実行結果を保存できませんでした。",
                                           "action": "保存先の空き容量と本体の印刷結果を確認してください。"}


class Server(ThreadingHTTPServer):
    def __init__(self, port: int, reservations: Reservations):
        super().__init__(("127.0.0.1", port), Handler)
        self.reservations = reservations
        self.token = secrets.token_urlsafe(32)
        self.origin = f"http://127.0.0.1:{self.server_port}"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args) -> None:
        pass

    def _reply(self, status: int, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data: dict) -> None:
        self._reply(status, json.dumps(data, ensure_ascii=False).encode())

    def _authorized(self, *, api: bool) -> bool:
        server = self.server
        if self.headers.get("Host") != urlsplit(server.origin).netloc:
            self._json(403, {"error": "invalid host"})
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin != server.origin:
            self._json(403, {"error": "invalid origin"})
            return False
        if api and not secrets.compare_digest(self.headers.get("X-A1print-Token", ""), server.token):
            self._json(403, {"error": "invalid session"})
            return False
        return True

    def do_GET(self) -> None:
        if not self._authorized(api=self.path != "/"):
            return
        if self.path == "/":
            html = Path(__file__).with_name("data").joinpath("gui.html").read_text(encoding="utf-8")
            self._reply(200, html.replace("__TOKEN__", self.server.token).encode(), "text/html; charset=utf-8")
        elif self.path == "/api/state":
            self._json(200, self.server.reservations.snapshot())
        elif urlsplit(self.path).path == "/api/thumbnail":
            params = parse_qs(urlsplit(self.path).query)
            reservations = self.server.reservations
            with reservations.lock:
                try:
                    index = int(params.get("index", ["0"])[0])
                    if params.get("run", [""])[0] != reservations.run_id or not 1 <= index <= len(reservations.jobs):
                        raise ValueError()
                    self._json(200, {"thumbnail": reservations.jobs[index - 1].thumbnail})
                except ValueError:
                    self._json(404, {"error": "preview not found"})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if not self._authorized(api=True):
            return
        reservations = self.server.reservations
        try:
            length = int(self.headers.get("Content-Length", "0"))
            route = urlsplit(self.path)
            if route.path == "/api/upload":
                if not 0 < length <= MAX_ARCHIVE:
                    raise ValueError("ファイルは512 MiB以下で指定してください。")
                name = parse_qs(route.query).get("name", [""])[0]
                if not name or "/" in name or "\\" in name or "\x00" in name:
                    raise ValueError("invalid filename")
                if Path(name).suffix.lower() not in {".stl", ".3mf"}:
                    raise ValueError("STL／3MFファイルを指定してください。")
                with reservations.lock:
                    reservations._editable()
                    folder = reservations.root / "inputs" / uuid.uuid4().hex
                    folder.mkdir(parents=True)
                    source = folder / name
                    try:
                        with source.open("wb") as output:
                            remaining = length
                            while remaining:
                                block = self.rfile.read(min(1024 * 1024, remaining))
                                if not block:
                                    raise ValueError("incomplete upload")
                                output.write(block)
                                remaining -= len(block)
                        role = parse_qs(route.query).get("role", ["print"])[0]
                        if role == "swap":
                            reservations.set_swap(source)
                        elif role == "print":
                            reservations.add(source)
                        else:
                            raise ValueError("invalid upload role")
                    except Exception:
                        source.unlink(missing_ok=True)
                        raise
            else:
                if not 0 < length <= 64 * 1024:
                    raise ValueError("invalid request size")
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("invalid request")
                if route.path == "/api/entries":
                    reservations.edit(data["entries"])
                elif route.path == "/api/filament":
                    reservations.set_filament(data["use_ams"], data["mapping"])
                elif route.path == "/api/prepare":
                    reservations.prepare()
                elif route.path == "/api/requeue":
                    reservations.requeue_remaining(data.get("unknown_indices", []))
                elif route.path == "/api/profile":
                    reservations.set_profile(data.get("profile"), selected=data.get("selected"))
                elif route.path == "/api/watch/reprint":
                    reservations.reprint(data["id"], data.get("copies", 1), data.get("plates"))
                elif route.path == "/api/start":
                    reservations.start(data.get("confirmed", False),
                                       wait_current=data.get("wait_current") is True,
                                       current_swap=data.get("current_swap"),
                                       swap_after_last=data.get("swap_after_last") is True)
                elif route.path == "/api/status":
                    reservations.read_status()
                elif route.path == "/api/swap":
                    reservations.swap_now(data.get("confirmed", False),
                                          wait_current=data.get("wait_current") is True,
                                          current_swap=data.get("current_swap"))
                elif route.path == "/api/stop":
                    reservations.request_stop()
                else:
                    self._json(404, {"error": "not found"})
                    return
            self._json(200, reservations.snapshot())
        except (ValueError, KeyError, TypeError, UnicodeError) as exc:
            self.close_connection = True
            self._json(400, {"error": str(exc)})
        except Exception:
            self.close_connection = True
            self._json(500, {"error": "処理できませんでした。ローカルの保存先を確認してください。"})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local browser GUI for A1 TL-Swap reservations")
    parser.add_argument("--port", type=int, help="default: [gui] port in the config file, else 8765")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--output-dir", type=Path, default=Path("plates/gui"))
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--slicer", help="override the saved slicer executable")
    for name in ("machine", "process", "filament"):
        parser.add_argument(f"--{name}", type=Path)
    parser.add_argument("--ams-mapping", help="project filaments 1,2,... -> AMS Lite slots 0–3; -1 unused")
    parser.add_argument("--timeout", type=duration)
    parser.add_argument("--between-seconds", type=duration)
    parser.add_argument("--swap-job", type=Path)
    parser.add_argument("--swap-timeout", type=duration)
    parser.add_argument("--watch-dir", type=Path, action="append", default=[],
                        help="watch sliced 3MF exports recursively; auto-reserve, never auto-start (repeatable)")
    args = parser.parse_args(argv)
    try:
        # Startup defaults only; printer credentials stay unread until a network action.
        defaults = load_gui_defaults(args.config)
    except (OSError, ValueError) as exc:
        parser.error(f"cannot read [gui] defaults from {args.config.name}: {exc}")
    for key, fallback in (("port", 8765), ("timeout", 43200), ("between_seconds", 5),
                          ("swap_timeout", 600), ("swap_job", None)):
        if getattr(args, key) is None:
            setattr(args, key, defaults.get(key, fallback))
    if not args.watch_dir:
        args.watch_dir = list(defaults.get("watch_dirs", ()))
    if not defaults.get("open_browser", True):
        args.no_browser = True
    if not 0 <= args.port <= 65535:
        parser.error("port must be between 0 and 65535")
    server = None
    try:
        reservations = Reservations(Options(
            output=args.output_dir, config=args.config, slicer=args.slicer,
            machine=args.machine, process=args.process, filament=args.filament,
            timeout=args.timeout, between_seconds=args.between_seconds,
            swap_job=args.swap_job, swap_timeout=args.swap_timeout,
            watch_dirs=tuple(args.watch_dir),
            ams_mapping=parse_mapping(args.ams_mapping) if args.ams_mapping is not None else None))
        server = Server(args.port, reservations)
        if reservations.watcher:
            reservations.watcher.start()
        print(f"A1 print GUI: {server.origin}", flush=True)
        if not args.no_browser:
            webbrowser.open(server.origin)
        server.serve_forever()
    except KeyboardInterrupt:
        if server is not None:
            server.reservations.stop.set()
        print("GUI stopped; current physical print is not cancelled.", flush=True)
    except Exception as exc:
        print(f"GUI could not start: {type(exc).__name__}", flush=True)
        return 1
    finally:
        if server is not None and server.reservations.watcher:
            server.reservations.watcher.close()
        if server is not None:
            server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

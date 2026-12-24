"""Persist execution outcomes and build an offline queue from selected leftovers."""

from __future__ import annotations

import json
from pathlib import Path
import re
import uuid

from .archive import sha256
from .filament import FilamentSettings
from .speed import speed_level


def save_json(path: Path, value: object) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def load_history(root: Path) -> dict | None:
    path = root / "recovery.json"
    if not path.exists():
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("version") != 2 or not isinstance(value.get("jobs"), list):
        raise ValueError("invalid execution history")
    return value


def public_history(history: dict | None) -> dict | None:
    if not history:
        return None
    jobs = [{"index": i, "name": job["name"], "plate": job["plate"], "copy_index": job.get("copy_index", 1),
             "state": job["state"] if job["state"] in {"waiting", "finished"} else "unknown"}
            for i, job in enumerate(history["jobs"], 1)]
    return {"jobs": jobs, "phase": history["phase"], "swaps": history.get("swaps", []),
            "requeued": history.get("requeued", False)}


def remaining_entries(root: Path, history: dict, unknown_indices: list[int]) -> list[dict]:
    """Copy validated archives; never infer success or replay uncertain operations."""
    if history.get("requeued"):
        raise ValueError("この実行結果は再予約済みです。現在の予約を確認してください。")
    if not isinstance(unknown_indices, list) or any(type(i) is not int for i in unknown_indices):
        raise ValueError("結果不明のプレートを番号で指定してください。")
    unknown = {i for i, job in enumerate(history["jobs"], 1)
               if job["state"] not in {"waiting", "finished"}}
    if len(set(unknown_indices)) != len(unknown_indices) or not set(unknown_indices) <= unknown:
        raise ValueError("結果不明のプレートだけを追加選択できます。")
    selected = [job for i, job in enumerate(history["jobs"], 1)
                if job["state"] == "waiting" or i in unknown_indices]
    if not selected:
        raise ValueError("再予約するプレートがありません。")
    # Validate everything before creating copies or changing reservations.
    checked = {}
    for job in selected:
        if job.get("data_id") and (not job.get("request_id") or not job.get("unit_id")):
            raise ValueError("実行履歴の印刷依頼・実行IDが不足しています。")
        archive = (root / job["archive"]).resolve()
        if not archive.is_relative_to(root / "runs") or not archive.is_file():
            raise ValueError("保存済みの印刷データが見つかりません。元の入力を追加してください。")
        if not re.fullmatch(r"Metadata/plate_[1-9]\d*\.gcode", job["plate"]):
            raise ValueError("invalid saved plate")
        FilamentSettings(job["use_ams"], tuple(job["ams_mapping"]))
        if job.get("speed_percent") is not None:
            speed_level(job["speed_percent"])
        digest = checked.setdefault(archive, None)
        if digest is None:
            digest = sha256(archive)
            checked[archive] = digest
        if digest != job["sha256"]:
            raise ValueError("保存済みの印刷データが変更されています。元の入力から検証してください。")
    copies: dict[Path, Path] = {}
    entries = []
    previous = None
    for job in selected:
        archive = (root / job["archive"]).resolve()
        if archive not in copies:
            folder = root / "inputs" / uuid.uuid4().hex
            folder.mkdir(parents=True)
            name = Path(job["name"]).name
            source = folder / (name if name.lower().endswith(".3mf") else Path(name).stem + ".gcode.3mf")
            source.write_bytes(archive.read_bytes())
            copies[archive] = source
        mapping = list(job["ams_mapping"])
        key = (archive, job["use_ams"], job.get("speed_percent"), job.get("data_id"), job.get("request_id"))
        # Prepared mappings mask unused numbers as -1. Merge compatible masks so
        # repetitions of a multicolour project stay within the reservation limit.
        old_mapping = entries[-1]["filament"]["mapping"] if key == previous else []
        compatible = (key == previous and len(old_mapping) == len(mapping) and
                      all(a == b or a < 0 or b < 0 for a, b in zip(old_mapping, mapping)))
        if compatible:
            entries[-1]["plates"].append(job["plate"])
            entries[-1]["filament"]["mapping"] = [b if a < 0 else a for a, b in zip(old_mapping, mapping)]
            if job.get("data_id"):
                entries[-1]["unit_ids"].append(job["unit_id"])
        else:
            entries.append({"id": uuid.uuid4().hex, "source": str(copies[archive].relative_to(root)),
                            "copies": 1, "plates": [job["plate"]], "sha256": job["sha256"],
                            "filament": {"use_ams": job["use_ams"], "mapping": mapping},
                            "speed_percent": job.get("speed_percent")})
            if job.get("data_id"):
                entries[-1]["data_id"] = job["data_id"]
                entries[-1]["request_id"] = job["request_id"]
                entries[-1]["unit_ids"] = [job["unit_id"]]
        previous = key
    if len(entries) > 100:
        raise ValueError("再予約は100件までです。元の入力を分けて追加してください。")
    return entries

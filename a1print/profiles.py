"""Named local slicer settings, saved without reading printer credentials."""

from __future__ import annotations

import json
from pathlib import Path

from .recovery import save_json


class Profiles:
    def __init__(self, root: Path):
        self.path = root / "profiles.json"
        self.data = {"selected": None, "items": []}
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise ValueError("invalid saved profiles")
            if len(data["items"]) > 30 or any(not isinstance(p, dict) for p in data["items"]):
                raise ValueError("invalid saved profiles")
            self.data = data

    def save(self, profile: dict) -> None:
        if not isinstance(profile, dict):
            raise ValueError("スライサー設定を指定してください。")
        fields = ("name", "executable", "machine", "process", "filament")
        if any(not isinstance(profile.get(k), str) or not profile[k].strip() for k in fields):
            raise ValueError("設定名、スライサー、3つのJSONプロファイルを指定してください。")
        clean = {key: profile[key].strip() for key in fields}
        if len(clean["name"]) > 100 or any(len(v) > 4096 or "\x00" in v for v in clean.values()):
            raise ValueError("設定名またはパスが長すぎます。")
        for key in ("machine", "process", "filament"):
            path = Path(clean[key]).expanduser().resolve()
            if ";" in str(path) or not path.is_file():
                raise ValueError(f"{key}: このPC上のJSONファイルを指定してください。")
            if not isinstance(json.loads(path.read_text(encoding="utf-8")), dict):
                raise ValueError(f"{key}: JSONオブジェクトが必要です。")
            clean[key] = str(path)
        items = [p for p in self.data["items"] if p["name"] != clean["name"]] + [clean]
        if len(items) > 30:
            raise ValueError("スライサー設定は30件までです。")
        data = {"selected": clean["name"], "items": items}
        save_json(self.path, data)
        self.data = data

    def select(self, name: str | None) -> None:
        if name is not None and name not in [p["name"] for p in self.data["items"]]:
            raise ValueError("保存済みのスライサー設定を選択してください。")
        data = {**self.data, "selected": name}
        save_json(self.path, data)
        self.data = data

    def selected(self) -> dict | None:
        return next((p for p in self.data["items"] if p["name"] == self.data["selected"]), None)

"""Persistent JSON registry of apps installed via AutoInstaller."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

from autoinstaller.models import InstalledApp


def get_data_dir() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    data_dir = base / "autoinstaller"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_registry_path() -> Path:
    return get_data_dir() / "registry.json"


class AppRegistry:
    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or get_registry_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _load_raw(self) -> dict[str, dict]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("apps"), dict):
                return data["apps"]
        except (OSError, json.JSONDecodeError):
            pass
        return {}

    def _save_raw(self, apps: dict[str, dict]) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        payload = {"version": 1, "apps": apps}
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def list_apps(self) -> list[InstalledApp]:
        raw = self._load_raw()
        items = [InstalledApp.from_dict(v) for v in raw.values()]
        items.sort(key=lambda a: a.name.lower())
        return items

    def get(self, slug: str) -> Optional[InstalledApp]:
        raw = self._load_raw()
        entry = raw.get(slug)
        return InstalledApp.from_dict(entry) if entry else None

    def upsert(self, app: InstalledApp) -> None:
        raw = self._load_raw()
        raw[app.slug] = app.to_dict()
        self._save_raw(raw)

    def remove(self, slug: str) -> bool:
        raw = self._load_raw()
        if slug not in raw:
            return False
        del raw[slug]
        self._save_raw(raw)
        return True

"""Persistent user settings (default capture folder, last selected serial)."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from ccp_app.constants import DEFAULT_OUTPUT_DIR, SETTINGS_VERSION


def resolve_output_dir(raw_path: str, default_dir: Path | None = None) -> Path:
    """Resolve a user-configured save directory, falling back to Downloads when empty."""
    cleaned = raw_path.strip()
    if not cleaned:
        return default_dir if default_dir is not None else DEFAULT_OUTPUT_DIR
    return Path(cleaned).expanduser()


class AppSettingsStore:
    """Atomically persisted user preferences (default capture folder, last serial, etc.)."""

    def __init__(self, path: Path, default_output_dir: Path | None = None) -> None:
        self.path = path
        self.default_output_dir = default_output_dir if default_output_dir is not None else DEFAULT_OUTPUT_DIR
        self.output_dir: Path = self.default_output_dir
        self.last_serial: str = ""

    def load(self) -> list[str]:
        self.output_dir = self.default_output_dir
        self.last_serial = ""
        if not self.path.exists():
            return []
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or payload.get("version") != SETTINGS_VERSION:
                raise ValueError("Unsupported settings file version.")
            raw_dir = payload.get("output_dir", "")
            if not isinstance(raw_dir, str):
                raise ValueError("Invalid output_dir setting.")
            raw_serial = payload.get("last_serial", "")
            if not isinstance(raw_serial, str):
                raise ValueError("Invalid last_serial setting.")
            self.output_dir = resolve_output_dir(raw_dir, self.default_output_dir)
            self.last_serial = raw_serial.strip()
            return []
        except (OSError, json.JSONDecodeError, ValueError) as error:
            return [f"Could not load settings ({self.path.name}): {error}"]

    def set_output_dir(self, raw_path: str) -> Path:
        resolved = resolve_output_dir(raw_path, self.default_output_dir)
        self.output_dir = resolved
        self.save()
        return resolved

    def set_last_serial(self, serial: str) -> str:
        clean = serial.strip()
        if clean == self.last_serial:
            return clean
        self.last_serial = clean
        self.save()
        return clean

    def save(self) -> None:
        payload = {
            "version": SETTINGS_VERSION,
            "output_dir": str(self.output_dir),
            "last_serial": self.last_serial,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", newline="\n", delete=False, dir=self.path.parent, suffix=".tmp"
            ) as temp_file:
                json.dump(payload, temp_file, ensure_ascii=False, indent=2)
                temp_file.write("\n")
                temp_file.flush()
                os.fsync(temp_file.fileno())
                temp_path = Path(temp_file.name)
            os.replace(temp_path, self.path)
        finally:
            if temp_path is not None and temp_path.exists():
                temp_path.unlink(missing_ok=True)

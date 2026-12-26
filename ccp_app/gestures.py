"""Touch event recording, gesture classification, profile persistence, and replay command builders."""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

from ccp_app.constants import (
    GESTURE_LABELS,
    GESTURE_PROFILE_VERSION,
    MAX_GESTURE_DURATION_MS,
    MAX_PROFILE_GESTURES,
)

_KERNEL_TS_RE = re.compile(r"^\[\s*(\d+(?:\.\d+)?)\s*\]")


class GestureProfileStore:
    """Small, validated and atomically-written JSON store for gesture profiles."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.profiles: dict[str, dict[str, object]] = {}

    @staticmethod
    def validate_name(name: str) -> str:
        clean = " ".join(name.strip().split())
        if not clean:
            raise ValueError("Profile name cannot be empty.")
        if len(clean) > 80:
            raise ValueError("Profile name must contain at most 80 characters.")
        if any(ord(char) < 32 for char in clean):
            raise ValueError("Profile name contains unsupported control characters.")
        return clean

    @staticmethod
    def _validate_int(value: object, minimum: int, maximum: int, field: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            raise ValueError(f"Invalid {field} value.")
        return value

    @classmethod
    def validate_profile(cls, profile: object) -> dict[str, object]:
        if not isinstance(profile, dict):
            raise ValueError("Profile must be a JSON object.")
        name = cls.validate_name(str(profile.get("name", "")))
        width = cls._validate_int(profile.get("screen_width"), 1, 32_768, "screen width")
        height = cls._validate_int(profile.get("screen_height"), 1, 32_768, "screen height")
        gestures = profile.get("gestures")
        if not isinstance(gestures, list) or len(gestures) > MAX_PROFILE_GESTURES:
            raise ValueError("Invalid gesture list.")

        clean_gestures: list[dict[str, object]] = []
        last_offset = -1
        coordinate_fields = (
            "x",
            "y",
            "x1",
            "y1",
            "x2",
            "y2",
            "p1x1",
            "p1y1",
            "p1x2",
            "p1y2",
            "p2x1",
            "p2y1",
            "p2x2",
            "p2y2",
        )
        required_coordinates = {
            "tap": ("x", "y"),
            "double_tap": ("x", "y"),
            "long_press": ("x", "y"),
            "swipe": ("x1", "y1", "x2", "y2"),
            "zoom_in": ("p1x1", "p1y1", "p1x2", "p1y2", "p2x1", "p2y1", "p2x2", "p2y2"),
            "zoom_out": ("p1x1", "p1y1", "p1x2", "p1y2", "p2x1", "p2y1", "p2x2", "p2y2"),
        }
        for raw in gestures:
            if not isinstance(raw, dict) or raw.get("type") not in GESTURE_LABELS:
                raise ValueError("Profile contains an unsupported gesture.")
            gesture = dict(raw)
            kind = str(gesture["type"])
            if any(field not in gesture for field in required_coordinates[kind]):
                raise ValueError(f"{GESTURE_LABELS[kind]} is missing required coordinates.")
            if kind == "double_tap" and "gap_ms" not in gesture:
                raise ValueError("Double tap is missing its interval.")
            offset = cls._validate_int(gesture.get("offset_ms"), 0, 86_400_000, "gesture offset")
            if offset < last_offset:
                raise ValueError("Gesture offsets must be ordered.")
            last_offset = offset
            duration = cls._validate_int(gesture.get("duration_ms", 1), 1, MAX_GESTURE_DURATION_MS, "gesture duration")
            gesture["duration_ms"] = duration
            if "gap_ms" in gesture:
                gesture["gap_ms"] = cls._validate_int(gesture["gap_ms"], 20, 1000, "double-tap interval")
            for field in coordinate_fields:
                if field in gesture:
                    maximum = width - 1 if "x" in field else height - 1
                    gesture[field] = cls._validate_int(gesture[field], 0, maximum, field)
            clean_gestures.append(gesture)

        return {
            "name": name,
            "screen_width": width,
            "screen_height": height,
            "created_at": str(profile.get("created_at", datetime.now().isoformat(timespec="seconds"))),
            "updated_at": str(profile.get("updated_at", datetime.now().isoformat(timespec="seconds"))),
            "gestures": clean_gestures,
        }

    def load(self) -> list[str]:
        self.profiles = {}
        if not self.path.exists():
            return []
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or payload.get("version") != GESTURE_PROFILE_VERSION:
                raise ValueError("Unsupported gesture profile file version.")
            raw_profiles = payload.get("profiles", [])
            if not isinstance(raw_profiles, list):
                raise ValueError("Invalid profile file.")
            errors: list[str] = []
            for raw in raw_profiles:
                try:
                    profile = self.validate_profile(raw)
                    self.profiles[str(profile["name"])] = profile
                except ValueError as error:
                    errors.append(str(error))
            return errors
        except (OSError, json.JSONDecodeError, ValueError) as error:
            return [f"Could not load gesture profiles: {error}"]

    def save(self) -> None:
        payload = {
            "version": GESTURE_PROFILE_VERSION,
            "profiles": list(self.profiles.values()),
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


class TouchEventRecorder:
    """Convert a live `getevent -lt` stream into device-pixel gesture records.

    Uses monotonic kernel timestamps from `[  123.456789]` when available so
    ADB pipe buffering jitter does not distort gesture durations or intervals,
    falling back seamlessly to host `received_at` when kernel timestamps are
    absent or non-monotonic.
    """

    def __init__(
        self,
        screen_size: tuple[int, int],
        x_range: tuple[int, int],
        y_range: tuple[int, int],
        rotation: int,
        started_at: float,
    ) -> None:
        self.screen_size = screen_size
        self.x_range = x_range
        self.y_range = y_range
        self.rotation = rotation % 4
        self.started_at = started_at
        self.current_slot = 0
        self.slots: dict[int, dict[str, object]] = {}
        self.session: dict[str, object] | None = None
        self.gestures: list[dict[str, object]] = []
        self.last_event_at = started_at
        self._kernel_offset: float | None = None
        self._last_kernel_ts: float | None = None

    @staticmethod
    def _kernel_timestamp(line: str) -> float | None:
        match = _KERNEL_TS_RE.match(line.lstrip())
        if match is None:
            return None
        try:
            return float(match.group(1))
        except ValueError:
            return None

    def _resolve_event_time(self, line: str, received_at: float) -> float:
        kernel_ts = self._kernel_timestamp(line)
        if kernel_ts is None:
            return received_at
        if self._kernel_offset is None or (
            self._last_kernel_ts is not None and kernel_ts < self._last_kernel_ts
        ):
            self._kernel_offset = received_at - kernel_ts
        self._last_kernel_ts = kernel_ts
        return kernel_ts + self._kernel_offset

    @staticmethod
    def _event_parts(line: str) -> tuple[str, str, str] | None:
        if "]" in line:
            line = line.split("]", 1)[1].strip()
        parts = line.split()
        if parts and parts[0].endswith(":"):
            parts = parts[1:]
        for index, token in enumerate(parts):
            if token in {"EV_ABS", "EV_KEY", "EV_SYN"} and len(parts) >= index + 3:
                return token, parts[index + 1], parts[index + 2]
        return None

    @staticmethod
    def _event_value(value: str) -> int:
        if value.upper() in {"DOWN", "PRESS"}:
            return 1
        if value.upper() in {"UP", "RELEASE"}:
            return 0
        parsed = int(value, 16)
        return parsed - (1 << 32) if parsed & (1 << 31) else parsed

    def feed(self, line: str, received_at: float) -> None:
        event = self._event_parts(line)
        if event is None:
            return
        event_type, code, raw_value = event
        try:
            value = self._event_value(raw_value)
        except ValueError:
            return
        event_at = self._resolve_event_time(line, received_at)
        self.last_event_at = event_at

        if event_type == "EV_ABS":
            if code == "ABS_MT_SLOT":
                self.current_slot = max(0, value)
                return
            slot = self.slots.setdefault(self.current_slot, {"active": False})
            if code == "ABS_MT_TRACKING_ID":
                if value < 0:
                    slot["active"] = False
                else:
                    slot.clear()
                    slot.update({"active": True, "tracking_id": value, "down_at": event_at})
                return
            if code in {"ABS_MT_POSITION_X", "ABS_X"}:
                slot["raw_x"] = value
            elif code in {"ABS_MT_POSITION_Y", "ABS_Y"}:
                slot["raw_y"] = value
        elif event_type == "EV_KEY" and code == "BTN_TOUCH":
            slot = self.slots.setdefault(0, {"active": False})
            if value:
                slot["active"] = True
                slot["down_at"] = event_at
            else:
                slot["active"] = False
                slot.pop("raw_x", None)
                slot.pop("raw_y", None)
        elif event_type == "EV_SYN" and code in {"SYN_REPORT", "0000"}:
            self._commit_frame(event_at)

    def _raw_to_pixel(self, raw_x: int, raw_y: int) -> tuple[int, int]:
        min_x, max_x = self.x_range
        min_y, max_y = self.y_range
        nx = min(1.0, max(0.0, (raw_x - min_x) / max(1, max_x - min_x)))
        ny = min(1.0, max(0.0, (raw_y - min_y) / max(1, max_y - min_y)))
        width, height = self.screen_size
        if self.rotation == 1:
            px, py = ny, 1.0 - nx
        elif self.rotation == 2:
            px, py = 1.0 - nx, 1.0 - ny
        elif self.rotation == 3:
            px, py = 1.0 - ny, nx
        else:
            px, py = nx, ny
        return round(px * (width - 1)), round(py * (height - 1))

    def _commit_frame(self, timestamp: float) -> None:
        active: dict[int, tuple[int, int, float]] = {}
        for slot_number, slot in self.slots.items():
            if slot.get("active") and "raw_x" in slot and "raw_y" in slot:
                x, y = self._raw_to_pixel(int(slot["raw_x"]), int(slot["raw_y"]))
                active[slot_number] = (x, y, float(slot.get("down_at", timestamp)))

        if active and self.session is None:
            self.session = {"started_at": min(point[2] for point in active.values()), "pointers": {}}
        if self.session is not None:
            pointers = self.session["pointers"]
            assert isinstance(pointers, dict)
            for slot_number, (x, y, down_at) in active.items():
                pointer = pointers.setdefault(
                    slot_number,
                    {"start_x": x, "start_y": y, "start_at": down_at, "end_x": x, "end_y": y},
                )
                pointer["end_x"] = x
                pointer["end_y"] = y
            if not active:
                self._finish_session(timestamp)

    def _finish_session(self, ended_at: float) -> None:
        session = self.session
        self.session = None
        if session is None:
            return
        pointers = session["pointers"]
        if not isinstance(pointers, dict) or not pointers:
            return
        started_at = float(session["started_at"])
        duration_ms = min(MAX_GESTURE_DURATION_MS, max(1, round((ended_at - started_at) * 1000)))
        offset_ms = max(0, round((started_at - self.started_at) * 1000))
        ordered = sorted(pointers.values(), key=lambda pointer: float(pointer["start_at"]))
        if len(ordered) == 1:
            pointer = ordered[0]
            x1, y1 = int(pointer["start_x"]), int(pointer["start_y"])
            x2, y2 = int(pointer["end_x"]), int(pointer["end_y"])
            distance = math.hypot(x2 - x1, y2 - y1)
            threshold = max(12.0, math.hypot(*self.screen_size) * 0.01)
            if distance >= threshold:
                gesture = {
                    "type": "swipe",
                    "offset_ms": offset_ms,
                    "duration_ms": duration_ms,
                    "x1": x1,
                    "y1": y1,
                    "x2": x2,
                    "y2": y2,
                }
            else:
                kind = "long_press" if duration_ms >= 500 else "tap"
                gesture = {
                    "type": kind,
                    "offset_ms": offset_ms,
                    "duration_ms": duration_ms,
                    "x": round((x1 + x2) / 2),
                    "y": round((y1 + y2) / 2),
                }
        else:
            first, second = ordered[:2]
            initial_distance = math.hypot(
                int(first["start_x"]) - int(second["start_x"]),
                int(first["start_y"]) - int(second["start_y"]),
            )
            final_distance = math.hypot(
                int(first["end_x"]) - int(second["end_x"]),
                int(first["end_y"]) - int(second["end_y"]),
            )
            gesture = {
                "type": "zoom_in" if final_distance >= initial_distance else "zoom_out",
                "offset_ms": offset_ms,
                "duration_ms": duration_ms,
                "p1x1": int(first["start_x"]),
                "p1y1": int(first["start_y"]),
                "p1x2": int(first["end_x"]),
                "p1y2": int(first["end_y"]),
                "p2x1": int(second["start_x"]),
                "p2y1": int(second["start_y"]),
                "p2x2": int(second["end_x"]),
                "p2y2": int(second["end_y"]),
            }
        self.gestures.append(gesture)

    def finish(self, timestamp: float | None = None) -> list[dict[str, object]]:
        if self.session is not None:
            self._finish_session(timestamp or self.last_event_at)
        merged: list[dict[str, object]] = []
        index = 0
        while index < len(self.gestures):
            first = self.gestures[index]
            if index + 1 < len(self.gestures) and first["type"] == "tap":
                second = self.gestures[index + 1]
                gap = int(second["offset_ms"]) - int(first["offset_ms"])
                distance = math.hypot(
                    int(second.get("x", -9999)) - int(first["x"]),
                    int(second.get("y", -9999)) - int(first["y"]),
                )
                if second["type"] == "tap" and 20 <= gap <= 500 and distance <= max(30, min(self.screen_size) * 0.04):
                    merged.append(
                        {
                            "type": "double_tap",
                            "offset_ms": int(first["offset_ms"]),
                            "duration_ms": max(int(first["duration_ms"]), int(second["duration_ms"])),
                            "gap_ms": gap,
                            "x": round((int(first["x"]) + int(second["x"])) / 2),
                            "y": round((int(first["y"]) + int(second["y"])) / 2),
                        }
                    )
                    index += 2
                    continue
            merged.append(first)
            index += 1
        return merged


def parse_touch_device(capabilities: str) -> tuple[str, tuple[int, int], tuple[int, int]]:
    """Find the most likely touchscreen `/dev/input/eventN` and its X/Y ranges from `getevent -lp`."""
    candidates: list[tuple[int, str, tuple[int, int], tuple[int, int]]] = []
    blocks = re.split(r"(?=add device\s+\d+:)", capabilities)
    for block in blocks:
        path_match = re.search(r"add device\s+\d+:\s*(/dev/input/event\d+)", block)
        if path_match is None:
            continue
        x_match = re.search(
            r"ABS_MT_POSITION_X\s*:\s*value\s+-?\d+,\s*min\s+(-?\d+),\s*max\s+(-?\d+)", block
        )
        y_match = re.search(
            r"ABS_MT_POSITION_Y\s*:\s*value\s+-?\d+,\s*min\s+(-?\d+),\s*max\s+(-?\d+)", block
        )
        multitouch = x_match is not None and y_match is not None
        if not multitouch:
            x_match = re.search(r"\bABS_X\s*:\s*value\s+-?\d+,\s*min\s+(-?\d+),\s*max\s+(-?\d+)", block)
            y_match = re.search(r"\bABS_Y\s*:\s*value\s+-?\d+,\s*min\s+(-?\d+),\s*max\s+(-?\d+)", block)
        if x_match is None or y_match is None:
            continue
        score = 10 if multitouch else 3
        lowered = block.lower()
        if "touch" in lowered:
            score += 4
        if "btn_touch" in lowered:
            score += 2
        candidates.append(
            (
                score,
                path_match.group(1),
                (int(x_match.group(1)), int(x_match.group(2))),
                (int(y_match.group(1)), int(y_match.group(2))),
            )
        )
    if not candidates:
        raise ValueError("No readable touchscreen input device was found via 'getevent -lp'.")
    _, path, x_range, y_range = max(candidates, key=lambda item: item[0])
    return path, x_range, y_range


def gesture_input_text(gesture: dict[str, object], duration_override: int | None = None) -> str:
    """Format a validated gesture record into its Android shell `input touchscreen` command."""
    kind = str(gesture["type"])
    if duration_override is not None:
        duration = max(1, int(duration_override))
    else:
        duration = max(1, int(gesture.get("duration_ms", 1)))
    if kind == "tap":
        return f"input touchscreen tap {int(gesture['x'])} {int(gesture['y'])}"
    if kind == "double_tap":
        x, y = int(gesture["x"]), int(gesture["y"])
        gap_seconds = int(gesture["gap_ms"]) / 1000
        return f"input touchscreen tap {x} {y}; sleep {gap_seconds:.3f}; input touchscreen tap {x} {y}"
    if kind == "long_press":
        x, y = int(gesture["x"]), int(gesture["y"])
        return f"input touchscreen swipe {x} {y} {x} {y} {duration}"
    if kind == "swipe":
        return (
            f"input touchscreen swipe {int(gesture['x1'])} {int(gesture['y1'])} "
            f"{int(gesture['x2'])} {int(gesture['y2'])} {duration}"
        )
    first = (
        f"input touchscreen swipe {int(gesture['p1x1'])} {int(gesture['p1y1'])} "
        f"{int(gesture['p1x2'])} {int(gesture['p1y2'])} {duration}"
    )
    second = (
        f"input touchscreen swipe {int(gesture['p2x1'])} {int(gesture['p2y1'])} "
        f"{int(gesture['p2x2'])} {int(gesture['p2y2'])} {duration}"
    )
    return f"{first} & {second} & wait"


def gesture_adb_command(
    adb_base: list[str], gesture: dict[str, object], duration_override: int | None = None
) -> list[str]:
    """Build an ADB argv list for replaying a gesture.

    Compound shell scripts (`double_tap`, `zoom_in`, `zoom_out`) are passed
    directly to `adb shell` rather than nested `sh -c`, because `adb shell`
    joins arguments with spaces before running `/system/bin/sh -c` on Android.
    """
    kind = str(gesture["type"])
    if duration_override is not None:
        duration = max(1, int(duration_override))
    else:
        duration = max(1, int(gesture.get("duration_ms", 1)))
    if kind == "tap":
        return list(adb_base) + ["shell", "input", "touchscreen", "tap", str(int(gesture["x"])), str(int(gesture["y"]))]
    if kind == "long_press":
        x, y = str(int(gesture["x"])), str(int(gesture["y"]))
        return list(adb_base) + ["shell", "input", "touchscreen", "swipe", x, y, x, y, str(duration)]
    if kind == "swipe":
        return list(adb_base) + [
            "shell",
            "input",
            "touchscreen",
            "swipe",
            str(int(gesture["x1"])),
            str(int(gesture["y1"])),
            str(int(gesture["x2"])),
            str(int(gesture["y2"])),
            str(duration),
        ]
    return list(adb_base) + ["shell", gesture_input_text(gesture, duration_override=duration)]

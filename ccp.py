"""
AAOS Rotary Control Panel

A compact always-on-top Tkinter dashboard that sends ADB commands to simulate
an Android Automotive OS rotary controller.

Features:
- Nudge left, right, up, down
- Rotate counterclockwise / clockwise
- Center button
- Home and Back buttons
- Device screenshot (.png) and screen video (.mp4) capture to a configurable save folder using adb pull
- Custom command runner loaded from comands.txt / commands.txt
- Automatic physical touchscreen recording through adb getevent
- Named gesture profiles and timing-aware adb input replay
- Replay speed control and dry-run preview before replaying a profile
- Macro runner that chains several commands from macros.txt
- Detected device list dropdown with automatic serial selection
- Emergency stop (STOP ALL button or Esc) for every running action
- Confirmation dialogs before dangerous custom commands or macro steps
- Optional Always on top mode
- Vertically resizable window
- Windows console hiding support

Requirements:
- Python 3 with tkinter
- adb available in PATH, or set the full adb path in the UI
- An Android Automotive OS emulator/device connected and authorized
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import queue
import re
import shlex
import struct
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP_DIR = Path(__file__).resolve().parent
CUSTOM_COMMAND_PRIMARY_FILE = "comands.txt"  # Kept as requested by the user.
CUSTOM_COMMAND_FALLBACK_FILE = "commands.txt"
MACRO_FILE = "macros.txt"
SETTINGS_FILE = APP_DIR / "ccp_settings.json"
SETTINGS_VERSION = 1
DEFAULT_OUTPUT_DIR = Path.home() / "Downloads"
DEVICE_AUTO_POLL_INTERVAL_MS = 3000
GESTURE_PROFILE_FILE = APP_DIR / "gesture_profiles.json"
GESTURE_PROFILE_VERSION = 1
MAX_PROFILE_GESTURES = 5000
MAX_GESTURE_DURATION_MS = 10_000

GESTURE_LABELS = {
    "tap": "Tap",
    "double_tap": "Double tap",
    "long_press": "Long click",
    "swipe": "Swipe",
    "zoom_in": "Zoom in",
    "zoom_out": "Zoom out",
}

# AAOS hardware keycodes for physical panel buttons (injected via car_service).
KEY_CODES = {
    "tilt_up": 280,
    "tilt_down": 281,
    "tilt_left": 282,
    "tilt_right": 283,
    "enter": 23,
    "home": 3,
    "back": 4,
}
ROTARY_KEYS = frozenset({"rotate_left", "rotate_right"})
LONG_PRESS_THRESHOLD_MS = 500
ROTARY_HOLD_INITIAL_DELAY_MS = 350
ROTARY_HOLD_MIN_INTERVAL_MS = 80

# AAOS car_service commands and Android key events.
COMMANDS = {
    "rotate_left": ["shell", "cmd", "car_service", "inject-rotary"],
    "rotate_right": ["shell", "cmd", "car_service", "inject-rotary", "-c", "true"],
    "tilt_up": ["shell", "cmd", "car_service", "inject-key", "280"],
    "tilt_down": ["shell", "cmd", "car_service", "inject-key", "281"],
    "tilt_left": ["shell", "cmd", "car_service", "inject-key", "282"],
    "tilt_right": ["shell", "cmd", "car_service", "inject-key", "283"],
    "enter": ["shell", "cmd", "car_service", "inject-key", "23"],
    "home": ["shell", "cmd", "car_service", "inject-key", "3"],
    "back": ["shell", "cmd", "car_service", "inject-key", "4"],
}

ICONS = {
    "rotate_left": "left_rotation.png",
    "rotate_right": "right_rotation.png",
    "tilt_up": "up_arrow.png",
    "tilt_down": "down_arrow.png",
    "tilt_left": "left_arrow.png",
    "tilt_right": "right_arrow.png",
    "enter": "enter.png",
    "home": "home_button.png",
    "back": "back_button.png",
    "screenshot": "screen_shot.png",
}

ACTION_NAMES = {
    "rotate_left": "Rotate left",
    "rotate_right": "Rotate right",
    "tilt_up": "Tilt up",
    "tilt_down": "Tilt down",
    "tilt_left": "Tilt left",
    "tilt_right": "Tilt right",
    "enter": "Enter",
    "home": "Home",
    "back": "Back",
    "screenshot": "Screenshot",
}

TOOLTIPS = {
    "rotate_left": "Rotate counterclockwise (hold to spin continuously)",
    "rotate_right": "Rotate clockwise (hold to spin continuously)",
    "tilt_up": "Nudge up (press & hold like a physical key)",
    "tilt_down": "Nudge down (press & hold like a physical key)",
    "tilt_left": "Nudge left (press & hold like a physical key)",
    "tilt_right": "Nudge right (press & hold like a physical key)",
    "enter": "Center button (press & hold like a physical key)",
    "home": "Home button (press & hold like a physical key)",
    "back": "Back button (press & hold like a physical key)",
    "screenshot": "Capture device screenshot (.png) to the default save folder",
}


SAMPLE_COMMANDS_TEXT = """adb shell dumpsys window
adb shell dumpsys meminfo
adb devices
"""

SAMPLE_MACROS_TEXT = """# One macro per line:  Name :: command ;; command ;; wait 500 ;; command
# 'wait <ms>' pauses for that many milliseconds before the next command.
Home then back :: adb shell input keyevent 3 ;; wait 500 ;; adb shell input keyevent 4
"""

# Tokens and token pairs that make a custom command or macro step too risky to
# run silently. High risk destroys data or state that cannot be restored, so a
# confirmation dialog is required. Medium risk only disrupts the session.
HIGH_RISK_TOKENS = frozenset(
    {
        "rm", "dd", "mkfs", "wipe", "wipe_data", "-w",
        "reboot", "shutdown", "fastboot", "flashall", "recovery", "bootloader",
        "factory_reset",
    }
)
HIGH_RISK_PAIRS = frozenset({("pm", "uninstall"), ("pm", "clear"), ("pm", "reset")})
MEDIUM_RISK_TOKENS = frozenset({"disconnect", "force-stop", "disable-user"})
MEDIUM_RISK_PAIRS = frozenset({("settings", "put"), ("pm", "disable"), ("am", "kill")})

REPLAY_SPEEDS = ["0.25x", "0.5x", "1x", "1.5x", "2x"]


def assess_command_risk(tokens: list[str]) -> tuple[str, list[str]]:
    """Classify a built command as "high", "medium" or "none" risk.

    Matching works on whole lowercased tokens and adjacent token pairs so that
    harmless words containing a risky substring (e.g. "permissions") do not
    trigger a warning.
    """
    lowered = [token.lower() for token in tokens]
    matched = [token for token in lowered if token in HIGH_RISK_TOKENS]
    matched += [f"{a} {b}" for a, b in zip(lowered, lowered[1:]) if (a, b) in HIGH_RISK_PAIRS]
    if matched:
        return "high", matched

    matched = [token for token in lowered if token in MEDIUM_RISK_TOKENS]
    matched += [f"{a} {b}" for a, b in zip(lowered, lowered[1:]) if (a, b) in MEDIUM_RISK_PAIRS]
    if matched:
        return "medium", matched
    return "none", []


def build_key_event_command(
    adb_base: list[str],
    key: str,
    action: str | None = None,
    down_delay_ms: int | None = None,
) -> list[str]:
    """Build an AAOS `cmd car_service inject-key` command for a physical panel button.

    In AOSP CarShellCommand, options (-a down|up or -t down_delay_ms) must precede
    the key_code argument.
    """
    if key not in KEY_CODES:
        raise ValueError(f"Unsupported physical key: {key}")
    code = str(KEY_CODES[key])
    cmd = list(adb_base) + ["shell", "cmd", "car_service", "inject-key"]
    if action is not None:
        if action not in {"down", "up"}:
            raise ValueError(f"Unsupported key action: {action}")
        cmd.extend(["-a", action])
    elif down_delay_ms is not None and down_delay_ms > 0:
        cmd.extend(["-t", str(int(down_delay_ms))])
    cmd.append(code)
    return cmd


def build_key_fallback_command(adb_base: list[str], key: str, long_press: bool = False) -> list[str]:
    """Build a standard Android `input keyevent` fallback for non-AAOS devices."""
    if key not in KEY_CODES:
        raise ValueError(f"Unsupported physical key: {key}")
    cmd = list(adb_base) + ["shell", "input", "keyevent"]
    if long_press:
        cmd.append("--longpress")
    cmd.append(str(KEY_CODES[key]))
    return cmd


def detect_inject_key_fallback(output_lines: list[str]) -> str | None:
    """Inspect failed `inject-key -a down` output to determine if a fallback applies."""
    combined = "\n".join(output_lines).lower()
    if (
        "can't find service: car_service" in combined
        or "service car_service" in combined
        or "not found" in combined and "car_service" in combined
    ):
        return "input_keyevent"
    if (
        "unknown option" in combined
        or "invalid option" in combined
        or "invalid action" in combined
        or "unexpected argument" in combined
    ):
        return "inject_key_timed"
    return None


class PhysicalKeyController:
    """Serialize real-time hardware key DOWN/UP events through a single FIFO worker.

    Pressing a button immediately dispatches ACTION_DOWN so AAOS handles press,
    hold, and long-press in real time. Releasing dispatches ACTION_UP strictly
    after the matching ACTION_DOWN finishes, preventing out-of-order or stuck keys.
    """

    def __init__(
        self,
        executor,
        get_generation,
        on_log,
        on_status,
        start_worker: bool = True,
    ) -> None:
        self._executor = executor
        self._get_generation = get_generation
        self._on_log = on_log
        self._on_status = on_status
        self._queue: queue.Queue[dict[str, object] | None] = queue.Queue()
        self._pressed: dict[str, dict[str, object]] = {}
        self._fallback_modes: dict[int, str] = {}
        self._skipped_press_ids: set[int] = set()
        self._fallback_lock = threading.Lock()
        self._next_press_id = 0
        self._worker: threading.Thread | None = None
        if start_worker:
            self._worker = threading.Thread(target=self._worker_loop, daemon=True)
            self._worker.start()

    @property
    def pressed_keys(self) -> tuple[str, ...]:
        return tuple(self._pressed.keys())

    def is_pressed(self, key: str) -> bool:
        return key in self._pressed

    def pressed_since(self, key: str) -> float | None:
        state = self._pressed.get(key)
        return float(state["pressed_at"]) if state is not None else None

    def press(self, key: str, adb_base: list[str], now: float | None = None) -> bool:
        """Record a physical key press and enqueue ACTION_DOWN immediately."""
        if key not in KEY_CODES or key in self._pressed:
            return False
        self._next_press_id += 1
        press_id = self._next_press_id
        pressed_at = time.monotonic() if now is None else now
        base_copy = list(adb_base)
        self._pressed[key] = {
            "press_id": press_id,
            "adb_base": base_copy,
            "pressed_at": pressed_at,
        }
        cmd = build_key_event_command(base_copy, key, action="down")
        label = ACTION_NAMES.get(key, key)
        self._on_status(f"● Holding {label} (DOWN) — release to send UP")
        self._on_log(f"\n▶ {label} (DOWN)\n$ {' '.join(cmd)}\n")
        self._queue.put(
            {
                "kind": "down",
                "press_id": press_id,
                "key": key,
                "adb_base": base_copy,
                "cmd": cmd,
                "generation": self._get_generation(),
            }
        )
        return True

    def release(
        self, key: str, now: float | None = None, reason: str | None = None
    ) -> int | None:
        """Release a held key and enqueue ACTION_UP strictly behind its ACTION_DOWN."""
        state = self._pressed.pop(key, None)
        if state is None:
            return None
        released_at = time.monotonic() if now is None else now
        held_ms = max(0, round((released_at - float(state["pressed_at"])) * 1000))
        base_copy = list(state["adb_base"])  # type: ignore[arg-type]
        cmd = build_key_event_command(base_copy, key, action="up")
        label = ACTION_NAMES.get(key, key)
        reason_suffix = f", {reason}" if reason else ""
        self._on_status(f"{label} released (held {held_ms} ms)")
        self._on_log(f"▶ {label} (UP, held {held_ms} ms{reason_suffix})\n$ {' '.join(cmd)}\n")
        self._queue.put(
            {
                "kind": "up",
                "press_id": int(state["press_id"]),
                "key": key,
                "adb_base": base_copy,
                "cmd": cmd,
                "held_ms": held_ms,
                "generation": self._get_generation(),
            }
        )
        return held_ms

    def release_all(self, now: float | None = None, reason: str | None = None) -> list[str]:
        """Release every currently held key so none stay stuck down on the device."""
        released: list[str] = []
        for key in list(self._pressed.keys()):
            if self.release(key, now=now, reason=reason) is not None:
                released.append(key)
        return released

    def close(self) -> None:
        self._queue.put(None)

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                break
            try:
                self.process_item(item)
            finally:
                self._queue.task_done()

    def process_item(self, item: dict[str, object]) -> None:
        kind = str(item["kind"])
        press_id = int(item["press_id"])
        key = str(item["key"])
        adb_base = list(item["adb_base"])  # type: ignore[arg-type]
        generation = int(item["generation"])

        if kind == "down":
            if generation != self._get_generation():
                with self._fallback_lock:
                    self._skipped_press_ids.add(press_id)
                return
            lines, failed, stopped = self._executor(item["cmd"], 12.0, generation)
            if stopped:
                self._on_log("Key down stopped by emergency stop.\n")
                return
            if failed:
                fallback = detect_inject_key_fallback(lines)
                if fallback is not None:
                    with self._fallback_lock:
                        self._fallback_modes[press_id] = fallback
                    if fallback == "input_keyevent":
                        self._on_log(
                            "car_service unavailable on this device; will send input keyevent on release.\n"
                        )
                    else:
                        self._on_log(
                            "inject-key -a unsupported on this build; will send timed inject-key -t on release.\n"
                        )
                    return
            if lines:
                self._on_log("\n".join(lines) + "\n")
            return

        with self._fallback_lock:
            if press_id in self._skipped_press_ids:
                self._skipped_press_ids.discard(press_id)
                return
            fallback = self._fallback_modes.pop(press_id, None)

        if fallback == "input_keyevent":
            held_ms = int(item.get("held_ms", 0))
            is_long = held_ms >= LONG_PRESS_THRESHOLD_MS
            fallback_cmd = build_key_fallback_command(adb_base, key, long_press=is_long)
            mode_label = "long press" if is_long else "press"
            self._on_log(f"Fallback ({mode_label}, {held_ms} ms): $ {' '.join(fallback_cmd)}\n")
            lines, _, _ = self._executor(fallback_cmd, 12.0, generation)
            self._on_log(("\n".join(lines) if lines else "OK") + "\n")
            return

        if fallback == "inject_key_timed":
            held_ms = max(1, int(item.get("held_ms", 1)))
            fallback_cmd = build_key_event_command(adb_base, key, down_delay_ms=held_ms)
            self._on_log(f"Fallback (timed {held_ms} ms): $ {' '.join(fallback_cmd)}\n")
            timeout = max(12.0, held_ms / 1000 + 8.0)
            lines, _, _ = self._executor(fallback_cmd, timeout, generation)
            self._on_log(("\n".join(lines) if lines else "OK") + "\n")
            return

        lines, _, _ = self._executor(item["cmd"], 12.0, generation)
        self._on_log(("\n".join(lines) if lines else "OK") + "\n")


def resolve_output_dir(raw_path: str, default_dir: Path | None = None) -> Path:
    """Resolve a user-configured save directory, falling back to Downloads when empty."""
    cleaned = raw_path.strip()
    if not cleaned:
        return default_dir if default_dir is not None else DEFAULT_OUTPUT_DIR
    return Path(cleaned).expanduser()


def select_preferred_serial(
    devices: list[tuple[str, str]],
    current_serial: str,
    last_serial: str = "",
) -> str | None:
    """Choose the best ready ('device') serial to auto-select from `adb devices`.

    - Keeps `current_serial` if it is currently connected and ready.
    - Auto-selects the sole ready device when only one is ready.
    - When multiple devices are ready, prefers the remembered `last_serial`
      and otherwise picks the first ready device so ADB commands work right away.
    - Returns None if no device is in the 'device' state.
    """
    ready = [serial for serial, state in devices if state == "device"]
    if not ready:
        return None
    current = current_serial.strip()
    if current in ready:
        return current
    if len(ready) == 1:
        return ready[0]
    remembered = last_serial.strip()
    if remembered in ready:
        return remembered
    return ready[0]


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


def build_screenrecord_start_command(adb_base: list[str], remote_mp4: str, remote_pid: str) -> list[str]:
    """Build an adb shell command that records its PID and execs Android screenrecord.

    Passing the script directly to `adb shell` avoids nested `sh -c` argument
    splitting because `adb shell` joins arguments with spaces before running
    `/system/bin/sh -c` on the device.
    """
    script = f"echo $$ > {remote_pid}; exec screenrecord {remote_mp4}"
    return list(adb_base) + ["shell", script]


def build_screenrecord_stop_command(adb_base: list[str], remote_pid: str) -> list[str]:
    """Send POSIX SIGINT (-2) inside Android shell so screenrecord writes a valid MP4 moov atom."""
    script = (
        f"if [ -f {remote_pid} ]; then kill -2 $(cat {remote_pid}) 2>/dev/null; "
        "else pkill -2 screenrecord 2>/dev/null; fi"
    )
    return list(adb_base) + ["shell", script]


def build_logcat_command(adb_base: list[str]) -> list[str]:
    """Build an adb logcat command that streams timestamped device logs."""
    return list(adb_base) + ["logcat", "-v", "threadtime"]


def is_valid_mp4(path: Path) -> bool:
    """Return True if path exists and starts with an ISO BMFF 'ftyp' box."""
    try:
        if not path.exists() or path.stat().st_size < 12:
            return False
        with path.open("rb") as file:
            header = file.read(12)
        return len(header) >= 8 and header[4:8] == b"ftyp"
    except OSError:
        return False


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
        coordinate_fields = ("x", "y", "x1", "y1", "x2", "y2", "p1x1", "p1y1", "p1x2", "p1y2", "p2x1", "p2y1", "p2x2", "p2y2")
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
    """Convert a live getevent stream into device-pixel gesture records."""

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
        self.last_event_at = received_at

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
                    slot.update({"active": True, "tracking_id": value, "down_at": received_at})
                return
            if code in {"ABS_MT_POSITION_X", "ABS_X"}:
                slot["raw_x"] = value
            elif code in {"ABS_MT_POSITION_Y", "ABS_Y"}:
                slot["raw_y"] = value
        elif event_type == "EV_KEY" and code == "BTN_TOUCH":
            slot = self.slots.setdefault(0, {"active": False})
            if value:
                slot["active"] = True
                slot["down_at"] = received_at
            else:
                slot["active"] = False
        elif event_type == "EV_SYN" and code in {"SYN_REPORT", "0000"}:
            self._commit_frame(received_at)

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
                    "type": "swipe", "offset_ms": offset_ms, "duration_ms": duration_ms,
                    "x1": x1, "y1": y1, "x2": x2, "y2": y2,
                }
            else:
                kind = "long_press" if duration_ms >= 500 else "tap"
                gesture = {
                    "type": kind, "offset_ms": offset_ms, "duration_ms": duration_ms,
                    "x": round((x1 + x2) / 2), "y": round((y1 + y2) / 2),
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
                "p1x1": int(first["start_x"]), "p1y1": int(first["start_y"]),
                "p1x2": int(first["end_x"]), "p1y2": int(first["end_y"]),
                "p2x1": int(second["start_x"]), "p2y1": int(second["start_y"]),
                "p2x2": int(second["end_x"]), "p2y2": int(second["end_y"]),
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
                distance = math.hypot(int(second.get("x", -9999)) - int(first["x"]), int(second.get("y", -9999)) - int(first["y"]))
                if second["type"] == "tap" and 20 <= gap <= 500 and distance <= max(30, min(self.screen_size) * 0.04):
                    merged.append({
                        "type": "double_tap", "offset_ms": int(first["offset_ms"]),
                        "duration_ms": max(int(first["duration_ms"]), int(second["duration_ms"])),
                        "gap_ms": gap, "x": round((int(first["x"]) + int(second["x"])) / 2),
                        "y": round((int(first["y"]) + int(second["y"])) / 2),
                    })
                    index += 2
                    continue
            merged.append(first)
            index += 1
        return merged


def hide_console_window() -> None:
    """Hide the console window on Windows when the script is launched with python.exe."""
    if not sys.platform.startswith("win"):
        return
    try:
        console_window = ctypes.windll.kernel32.GetConsoleWindow()
        if console_window:
            ctypes.windll.user32.ShowWindow(console_window, 0)
    except Exception:
        # The GUI should still open even if the console cannot be hidden.
        pass


def subprocess_no_window_options() -> dict[str, object]:
    """Return subprocess options that prevent child console windows on Windows."""
    if not sys.platform.startswith("win"):
        return {}

    options: dict[str, object] = {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    options["startupinfo"] = startupinfo

    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if create_no_window:
        options["creationflags"] = create_no_window

    return options


class RotaryControlPanel(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("AAOS Rotary Panel")
        self.geometry("520x710")
        self.minsize(520, 610)
        # Allow changing only the vertical size. Width stays compact.
        self.resizable(False, True)

        self.icons: dict[str, tk.PhotoImage] = {}
        self.panel_buttons: dict[str, ttk.Button] = {}
        self.settings_store = AppSettingsStore(SETTINGS_FILE)
        settings_errors = self.settings_store.load()
        self.adb_path_var = tk.StringVar(value="adb")
        self.serial_var = tk.StringVar(value="")
        self.output_dir_var = tk.StringVar(value=str(self.settings_store.output_dir))
        self.repeat_var = tk.IntVar(value=1)
        self.delay_ms_var = tk.IntVar(value=80)
        self.always_on_top_var = tk.BooleanVar(value=True)
        self.last_command_var = tk.StringVar(value="Ready")
        self.custom_command_var = tk.StringVar(value="")
        self.custom_commands: list[str] = []
        self.command_file_path = self._resolve_command_file_path()
        self.command_file_name_var = tk.StringVar(value=self.command_file_path.name)
        self.gesture_store = GestureProfileStore(GESTURE_PROFILE_FILE)
        self.replay_stop_event = threading.Event()
        self.replay_process: subprocess.Popen[str] | None = None
        self.replay_process_lock = threading.Lock()
        self.touch_record_stop_event = threading.Event()
        self.touch_record_process: subprocess.Popen[str] | None = None
        self.touch_record_lock = threading.Lock()
        self.touch_recording = False
        self.video_recording = False
        self.video_record_stop_event = threading.Event()
        self.video_record_process: subprocess.Popen[str] | None = None
        self.video_record_lock = threading.Lock()
        self._video_record_meta: tuple[list[str], str] | None = None
        self._video_record_started_at: float | None = None
        self._video_status_after_id: str | None = None
        self.logcat_recording = False
        self.logcat_record_stop_event = threading.Event()
        self.logcat_record_process: subprocess.Popen[str] | None = None
        self.logcat_record_lock = threading.Lock()
        self._logcat_record_started_at: float | None = None
        self._logcat_status_after_id: str | None = None
        self.touch_profile_var = tk.StringVar(value="")
        self.touch_profile_name_var = tk.StringVar(value=datetime.now().strftime("Record %Y-%m-%d %H-%M-%S"))
        self.touch_status_var = tk.StringVar(value="Ready to record touch events from the connected device.")
        self.replay_speed_var = tk.StringVar(value="1x")
        self.macro_var = tk.StringVar(value="")
        self.macros: dict[str, list[str]] = {}
        self.macro_file_path = APP_DIR / MACRO_FILE
        self.macro_running = False
        # Shared emergency-stop plumbing: a generation counter invalidates every
        # running command/macro worker, and the process set lets STOP ALL
        # terminate the actual adb subprocesses.
        self.command_processes: set[subprocess.Popen[str]] = set()
        self.command_processes_lock = threading.Lock()
        self.command_stop_generation = 0
        self.physical_keys = PhysicalKeyController(
            executor=self._run_tracked_command,
            get_generation=self._command_generation,
            on_log=self._append_output_threadsafe,
            on_status=self._set_status_threadsafe,
        )
        self._hold_status_after_id: str | None = None
        self._held_rotary_key: str | None = None
        self._rotary_hold_after_id: str | None = None
        self._rotary_hold_in_flight = 0
        self._rotary_hold_lock = threading.Lock()
        self._device_check_in_flight = False
        self._device_poll_after_id: str | None = None
        self._last_seen_devices: list[tuple[str, str]] | None = None

        profile_errors = self.gesture_store.load()
        self._configure_style()
        self._build_ui()
        self._load_custom_commands(show_log=False)
        self._load_macros(show_log=False)
        for error in settings_errors + profile_errors:
            self._append_output(error + "\n")
        self._apply_window_mode()
        # Esc is the emergency stop, not "close app", so a stray keypress can
        # never dismiss the panel by accident.
        self.bind("<Escape>", lambda _: self.emergency_stop())
        self.bind("<FocusOut>", self._on_window_focus_out)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        # Automatically detect and connect to attached ADB devices right on startup.
        self.after(150, self._startup_device_check)

    def _configure_style(self) -> None:
        self.configure(bg="#151515")
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure("TFrame", background="#151515")
        style.configure("Panel.TFrame", background="#202020")
        style.configure("TLabel", background="#151515", foreground="#eeeeee", font=("Segoe UI", 8))
        style.configure("Title.TLabel", background="#151515", foreground="#ffffff", font=("Segoe UI", 13, "bold"))
        style.configure("Hint.TLabel", background="#151515", foreground="#bbbbbb", font=("Segoe UI", 8))
        style.configure("Panel.TLabel", background="#202020", foreground="#eeeeee", font=("Segoe UI", 8))
        style.configure("Panel.TCheckbutton", background="#202020", foreground="#eeeeee", font=("Segoe UI", 8))
        style.map(
            "Panel.TCheckbutton",
            background=[("active", "#202020")],
            foreground=[("active", "#ffffff")],
        )
        style.configure("TButton", font=("Segoe UI", 8, "bold"), padding=4)
        style.configure("Icon.TButton", padding=3)
        style.configure("Held.TButton", padding=3, background="#355d96", foreground="#ffffff")
        style.map(
            "Held.TButton",
            background=[("active", "#3f6eb0"), ("pressed", "#355d96")],
            foreground=[("active", "#ffffff"), ("pressed", "#ffffff")],
        )
        style.configure("TEntry", padding=3)
        style.configure("TSpinbox", padding=3)
        style.configure("TCombobox", padding=3)
        style.configure("Danger.TButton", foreground="#9b1c1c")
        style.configure("Record.TButton", foreground="#9b1c1c")

    def _build_ui(self) -> None:
        root = ttk.Frame(self, padding=10)
        root.pack(fill="both", expand=True)

        header = ttk.Frame(root)
        header.pack(fill="x")
        title = ttk.Label(header, text="AAOS Rotary Panel", style="Title.TLabel")
        title.pack(side="left")
        # A plain tk.Button (not ttk) so the stop control can have an
        # unmistakable red background.
        self.stop_all_button = tk.Button(
            header,
            text="■ STOP ALL (Esc)",
            command=self.emergency_stop,
            bg="#7a1414",
            fg="#ffffff",
            activebackground="#a51d1d",
            activeforeground="#ffffff",
            relief="flat",
            padx=10,
            pady=2,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        )
        self.stop_all_button.pack(side="right")

        hint = ttk.Label(
            root,
            text="ADB simulator for AAOS rotary input.",
            style="Hint.TLabel",
        )
        hint.pack(anchor="w", pady=(1, 7))

        config = ttk.Frame(root, style="Panel.TFrame", padding=7)
        config.pack(fill="x", pady=(0, 8))

        ttk.Label(config, text="ADB", style="Panel.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 5), pady=2)
        ttk.Entry(config, textvariable=self.adb_path_var, width=18).grid(row=0, column=1, sticky="ew", padx=(0, 8), pady=2)

        ttk.Label(config, text="Serial", style="Panel.TLabel").grid(row=0, column=2, sticky="w", padx=(0, 5), pady=2)
        # Editable combobox: values are filled by "Check devices", but a serial
        # can still be typed by hand.
        self.serial_combo = ttk.Combobox(config, textvariable=self.serial_var, width=18)
        self.serial_combo.grid(row=0, column=3, sticky="ew", padx=(0, 8), pady=2)
        self.serial_combo.bind("<<ComboboxSelected>>", lambda _: self._remember_selected_serial())
        self.serial_combo.bind("<Return>", lambda _: self._remember_selected_serial())
        self.serial_combo.bind("<FocusOut>", lambda _: self._remember_selected_serial())

        ttk.Button(config, text="Check devices", command=self.check_devices).grid(row=0, column=4, sticky="ew", pady=2)

        ttk.Label(config, text="Repeat", style="Panel.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 5), pady=2)
        ttk.Spinbox(config, from_=1, to=100, textvariable=self.repeat_var, width=5).grid(row=1, column=1, sticky="w", pady=2)

        ttk.Label(config, text="Delay ms", style="Panel.TLabel").grid(row=1, column=2, sticky="w", padx=(0, 5), pady=2)
        ttk.Spinbox(config, from_=0, to=2000, increment=10, textvariable=self.delay_ms_var, width=5).grid(row=1, column=3, sticky="w", pady=2)

        ttk.Checkbutton(
            config,
            text="Always on top",
            variable=self.always_on_top_var,
            command=self._apply_window_mode,
            style="Panel.TCheckbutton",
        ).grid(row=1, column=4, sticky="w", pady=2)

        ttk.Label(config, text="Save to", style="Panel.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 5), pady=(4, 2))
        self.output_dir_entry = ttk.Entry(config, textvariable=self.output_dir_var)
        self.output_dir_entry.grid(row=2, column=1, columnspan=3, sticky="ew", padx=(0, 8), pady=(4, 2))
        self.output_dir_entry.bind("<Return>", lambda _: self._commit_output_dir_entry())
        self.output_dir_entry.bind("<FocusOut>", lambda _: self._commit_output_dir_entry())

        output_actions = ttk.Frame(config, style="Panel.TFrame")
        output_actions.grid(row=2, column=4, sticky="ew", pady=(4, 2))
        browse_button = ttk.Button(output_actions, text="Browse…", command=self.choose_output_dir, width=7)
        browse_button.pack(side="left", fill="x", expand=True, padx=(0, 3))
        self._add_tooltip(browse_button, "Choose default folder for screenshots, videos, and logcat files")
        open_dir_button = ttk.Button(output_actions, text="Open", command=self.open_output_dir, width=5)
        open_dir_button.pack(side="left")
        self._add_tooltip(open_dir_button, "Open the default save folder")

        config.columnconfigure(1, weight=1)
        config.columnconfigure(3, weight=1)

        control = ttk.Frame(root, style="Panel.TFrame", padding=8)
        control.pack(anchor="center", pady=(0, 8))

        for c in range(5):
            control.columnconfigure(c, minsize=50)
        for r in range(3):
            control.rowconfigure(r, minsize=50)

        # Compact physical layout:
        # Log         | Video     | tilt up   | screenshot
        # rotate left | tilt left | enter     | tilt right | rotate right
        #             | back      | tilt down | home
        self.logcat_record_button = ttk.Button(
            control, text="Log", style="Icon.TButton", command=self.toggle_logcat_recording
        )
        self.logcat_record_button.grid(row=0, column=0, sticky="nsew", padx=3, pady=3)
        self.logcat_record_button.configure(width=4)
        self._add_tooltip(self.logcat_record_button, "Record device logcat (.txt) to the default save folder")
        self.video_record_button = ttk.Button(
            control, text="Video", style="Icon.TButton", command=self.toggle_video_recording
        )
        self.video_record_button.grid(row=0, column=1, sticky="nsew", padx=3, pady=3)
        self.video_record_button.configure(width=4)
        self._add_tooltip(self.video_record_button, "Record device screen video (.mp4) to the default save folder")
        self._add_icon_button(control, "tilt_up", 0, 2)
        self._add_icon_button(control, "screenshot", 0, 3)
        self._add_icon_button(control, "rotate_left", 1, 0)
        self._add_icon_button(control, "tilt_left", 1, 1)
        self._add_icon_button(control, "enter", 1, 2)
        self._add_icon_button(control, "tilt_right", 1, 3)
        self._add_icon_button(control, "rotate_right", 1, 4)
        self._add_icon_button(control, "back", 2, 1)
        self._add_icon_button(control, "tilt_down", 2, 2)
        self._add_icon_button(control, "home", 2, 3)

        custom = ttk.Frame(root, style="Panel.TFrame", padding=7)
        custom.pack(fill="x", pady=(0, 8))

        ttk.Label(custom, text="Command file", style="Panel.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 5), pady=2)
        ttk.Label(
            custom,
            textvariable=self.command_file_name_var,
            style="Panel.TLabel",
        ).grid(row=0, column=1, sticky="w", pady=2)

        ttk.Button(custom, text="Reload", command=self._reload_command_files).grid(
            row=0, column=2, sticky="ew", padx=(8, 4), pady=2
        )
        ttk.Button(custom, text="Run", command=self.run_selected_custom_command).grid(
            row=0, column=3, sticky="ew", padx=(4, 0), pady=2
        )

        self.custom_command_combo = ttk.Combobox(
            custom,
            textvariable=self.custom_command_var,
            values=[],
            state="readonly",
            width=52,
        )
        self.custom_command_combo.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(3, 2))

        ttk.Label(custom, text="Macro", style="Panel.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 5), pady=(8, 2))
        self.macro_combo = ttk.Combobox(custom, textvariable=self.macro_var, values=[], state="readonly")
        self.macro_combo.grid(row=2, column=1, columnspan=2, sticky="ew", pady=(8, 2))
        self.macro_run_button = ttk.Button(custom, text="Run macro", command=self.run_selected_macro)
        self.macro_run_button.grid(row=2, column=3, sticky="ew", pady=(8, 2))
        custom.columnconfigure(1, weight=1)

        gesture_panel = ttk.Frame(root, style="Panel.TFrame", padding=7)
        gesture_panel.pack(fill="x", pady=(0, 8))
        ttk.Label(gesture_panel, text="Touch recorder", style="Panel.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 5))
        self.touch_profile_combo = ttk.Combobox(
            gesture_panel, textvariable=self.touch_profile_var, state="readonly", width=25
        )
        self.touch_profile_combo.grid(row=0, column=1, columnspan=2, sticky="ew", padx=(0, 4))
        self.touch_profile_combo.bind("<<ComboboxSelected>>", self._touch_profile_selected)
        self.touch_replay_button = ttk.Button(gesture_panel, text="Replay", command=self.replay_saved_touch_profile)
        self.touch_replay_button.grid(row=0, column=3, padx=2)
        ttk.Button(gesture_panel, text="Delete", command=self.delete_saved_touch_profile, style="Danger.TButton").grid(
            row=0, column=4, padx=(2, 0)
        )

        ttk.Label(gesture_panel, text="Record name", style="Panel.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 5), pady=(5, 0))
        ttk.Entry(gesture_panel, textvariable=self.touch_profile_name_var).grid(
            row=1, column=1, sticky="ew", pady=(5, 0), padx=(0, 4)
        )
        ttk.Button(gesture_panel, text="Rename", command=self.rename_saved_touch_profile).grid(row=1, column=2, padx=2, pady=(5, 0))
        self.touch_record_button = ttk.Button(
            gesture_panel, text="● Record", command=self.start_touch_recording, style="Record.TButton"
        )
        self.touch_record_button.grid(row=1, column=3, padx=2, pady=(5, 0))
        self.touch_stop_button = ttk.Button(gesture_panel, text="■ Stop", command=self.stop_touch_recording, state="disabled")
        self.touch_stop_button.grid(row=1, column=4, padx=(2, 0), pady=(5, 0))
        ttk.Label(gesture_panel, textvariable=self.touch_status_var, style="Panel.TLabel", wraplength=330).grid(
            row=2, column=0, columnspan=3, sticky="w", pady=(6, 0)
        )
        ttk.Label(gesture_panel, text="Speed", style="Panel.TLabel").grid(row=2, column=3, sticky="e", padx=(8, 4), pady=(6, 0))
        self.replay_speed_combo = ttk.Combobox(
            gesture_panel, textvariable=self.replay_speed_var, values=REPLAY_SPEEDS, state="readonly", width=5
        )
        self.replay_speed_combo.grid(row=2, column=4, sticky="w", pady=(6, 0))
        gesture_panel.columnconfigure(1, weight=1)
        self._refresh_touch_profile_combo()

        command_box = ttk.Frame(root, style="Panel.TFrame", padding=7)
        command_box.pack(fill="both", expand=True)

        ttk.Label(command_box, text="Last command", style="Panel.TLabel").pack(anchor="w")
        ttk.Label(
            command_box,
            textvariable=self.last_command_var,
            background="#202020",
            foreground="#9be38f",
            font=("Consolas", 8),
        ).pack(anchor="w", pady=(1, 4))

        self.output = tk.Text(
            command_box,
            height=4,
            wrap="word",
            bg="#111111",
            fg="#eeeeee",
            insertbackground="#eeeeee",
            font=("Consolas", 8),
            relief="flat",
        )
        self.output.pack(fill="both", expand=True)

        bottom_bar = ttk.Frame(root, style="TFrame")
        bottom_bar.pack(fill="x", pady=(5, 0))
        ttk.Label(
            bottom_bar,
            text="Edit comands.txt / macros.txt, click Reload, then run. Esc = STOP ALL.",
            style="Hint.TLabel",
        ).pack(side="left")
        ttk.Sizegrip(bottom_bar).pack(side="right", anchor="se")

        self._append_output("Ready. Connect an AAOS emulator/device, then click a button.\n")

    def _on_close(self) -> None:
        self._cancel_device_poll()
        self.emergency_stop(log=False)
        self.physical_keys.close()
        self.destroy()

    def _on_window_focus_out(self, event: tk.Event) -> None:
        if event.widget is self:
            self._release_all_held_buttons(reason="focus lost")

    def emergency_stop(self, log: bool = True) -> None:
        """Immediately stop every running command, macro, replay, recording and screen refresh."""
        self._stop_rotary_hold()
        with self.command_processes_lock:
            self.command_stop_generation += 1
            processes = list(self.command_processes)
        for process in processes:
            if process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass
        # Release any currently held physical buttons using the new generation
        # so the Android device never stays stuck with a key held down.
        self._release_all_held_buttons(reason="emergency stop" if log else "window closed")
        self.stop_gesture_replay(silent=True)
        self.stop_touch_recording(silent=True)
        self.stop_video_recording(silent=True)
        self.stop_logcat_recording(silent=True)
        if log:
            self._append_output("■ EMERGENCY STOP — every running action was stopped.\n")
            self.last_command_var.set("Emergency stop")

    def _refresh_touch_profile_combo(self, selected: str | None = None) -> None:
        names = sorted(self.gesture_store.profiles, key=str.casefold)
        self.touch_profile_combo.configure(values=names)
        desired = selected if selected in self.gesture_store.profiles else self.touch_profile_var.get()
        self.touch_profile_var.set(desired if desired in self.gesture_store.profiles else "")

    def _touch_profile_selected(self, _: tk.Event | None = None) -> None:
        name = self.touch_profile_var.get()
        profile = self.gesture_store.profiles.get(name)
        if profile is None:
            return
        self.touch_profile_name_var.set(name)
        count = len(profile["gestures"])  # type: ignore[arg-type]
        self.touch_status_var.set(
            f"Selected '{name}': {count} command(s), {profile['screen_width']}×{profile['screen_height']}."
        )

    def rename_saved_touch_profile(self) -> None:
        old_name = self.touch_profile_var.get()
        if old_name not in self.gesture_store.profiles:
            self.touch_status_var.set("Select a saved profile before renaming it.")
            return
        try:
            new_name = GestureProfileStore.validate_name(self.touch_profile_name_var.get())
            if new_name != old_name and new_name in self.gesture_store.profiles:
                raise ValueError(f"A profile named '{new_name}' already exists.")
            profile = dict(self.gesture_store.profiles.pop(old_name))
            profile["name"] = new_name
            profile["updated_at"] = datetime.now().isoformat(timespec="seconds")
            self.gesture_store.profiles[new_name] = profile
            self.gesture_store.save()
        except (OSError, ValueError) as error:
            if "profile" in locals():
                self.gesture_store.profiles.pop(new_name, None)
                self.gesture_store.profiles[old_name] = profile
            self.touch_status_var.set(f"Rename failed: {error}")
            return
        self._refresh_touch_profile_combo(new_name)
        self.touch_profile_name_var.set(new_name)
        self.touch_status_var.set(f"Renamed '{old_name}' to '{new_name}'.")

    def delete_saved_touch_profile(self) -> None:
        name = self.touch_profile_var.get()
        if name not in self.gesture_store.profiles:
            self.touch_status_var.set("Select a saved profile before deleting it.")
            return
        if not messagebox.askyesno("Delete touch record?", f"Delete '{name}' permanently?", parent=self):
            return
        old_profile = self.gesture_store.profiles.pop(name)
        try:
            self.gesture_store.save()
        except OSError as error:
            self.gesture_store.profiles[name] = old_profile
            self.touch_status_var.set(f"Delete failed: {error}")
            return
        self._refresh_touch_profile_combo()
        self.touch_profile_name_var.set(datetime.now().strftime("Record %Y-%m-%d %H-%M-%S"))
        self.touch_status_var.set(f"Deleted '{name}'.")

    def start_touch_recording(self) -> None:
        if self.touch_recording or self.replay_process is not None:
            return
        try:
            name = GestureProfileStore.validate_name(self.touch_profile_name_var.get())
        except ValueError as error:
            self.touch_status_var.set(str(error))
            return
        if name in self.gesture_store.profiles and not messagebox.askyesno(
            "Replace touch record?", f"Recording will replace '{name}'. Continue?", parent=self
        ):
            return
        self.touch_recording = True
        self.touch_record_stop_event.clear()
        self.touch_record_button.configure(state="disabled")
        self.touch_replay_button.configure(state="disabled")
        self.touch_stop_button.configure(state="normal")
        self.touch_status_var.set("Preparing touch recorder: finding the touchscreen and current display…")
        adb_base = self._adb_base()
        threading.Thread(target=self._touch_record_worker, args=(name, adb_base), daemon=True).start()

    def stop_touch_recording(self, silent: bool = False) -> None:
        if not self.touch_recording:
            self.stop_gesture_replay(silent=silent)
            return
        self.touch_record_stop_event.set()
        with self.touch_record_lock:
            process = self.touch_record_process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
        if not silent:
            self.touch_status_var.set("Stopping and converting captured touch events to input commands…")

    @staticmethod
    def _parse_touch_device(capabilities: str) -> tuple[str, tuple[int, int], tuple[int, int]]:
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

    def _touch_record_worker(self, name: str, adb_base: list[str]) -> None:
        recorder: TouchEventRecorder | None = None
        error = ""
        try:
            capabilities_result = subprocess.run(
                adb_base + ["shell", "getevent", "-lp"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
                **subprocess_no_window_options(),
            )
            if capabilities_result.returncode != 0:
                raise RuntimeError(
                    capabilities_result.stderr.strip() or capabilities_result.stdout.strip() or "getevent capability query failed."
                )
            device_path, x_range, y_range = self._parse_touch_device(capabilities_result.stdout)

            temp_path = Path(tempfile.gettempdir()) / f"ccp_record_screen_{os.getpid()}_{threading.get_ident()}.png"
            remote_path = f"/data/local/tmp/ccp_record_screen_{os.getpid()}_{threading.get_ident()}.png"
            ok, capture_message = self._capture_png_to_path(adb_base, remote_path, temp_path)
            screen_size = self._png_dimensions(temp_path) if ok else None
            temp_path.unlink(missing_ok=True)
            if not ok or screen_size is None:
                raise RuntimeError(capture_message)

            rotation_result = subprocess.run(
                adb_base + ["shell", "dumpsys", "input"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
                **subprocess_no_window_options(),
            )
            rotation_values = re.findall(r"SurfaceOrientation:\s*([0-3])", rotation_result.stdout)
            if not rotation_values:
                rotation_values = re.findall(r"\bOrientation:\s*Rotation([0-3])", rotation_result.stdout)
            rotation = int(max(set(rotation_values), key=rotation_values.count)) if rotation_values else 0
            if self.touch_record_stop_event.is_set():
                raise RuntimeError("Recording cancelled before capture started.")

            process = subprocess.Popen(
                adb_base + ["shell", "getevent", "-lt", device_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                bufsize=1,
                **subprocess_no_window_options(),
            )
            with self.touch_record_lock:
                self.touch_record_process = process
            started_at = time.monotonic()
            recorder = TouchEventRecorder(screen_size, x_range, y_range, rotation, started_at)
            self.after(
                0,
                lambda: self.touch_status_var.set(
                    f"● RECORDING {device_path} — interact normally on the Android screen, then press Stop."
                ),
            )
            assert process.stdout is not None
            while not self.touch_record_stop_event.is_set():
                line = process.stdout.readline()
                if not line:
                    if process.poll() is not None:
                        break
                    continue
                recorder.feed(line, time.monotonic())
                if len(recorder.gestures) >= MAX_PROFILE_GESTURES:
                    error = f"Recording stopped at the safety limit of {MAX_PROFILE_GESTURES} gestures."
                    self.touch_record_stop_event.set()
                    break
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
            if not self.touch_record_stop_event.is_set() and process.returncode not in {0, -15, 1}:
                error = f"getevent stopped unexpectedly (exit {process.returncode})."
        except FileNotFoundError:
            error = "adb not found. Set the full ADB path or add adb to PATH."
        except subprocess.TimeoutExpired:
            error = "ADB timed out while preparing the touch recorder."
        except (OSError, RuntimeError, ValueError) as caught:
            error = str(caught)
        finally:
            with self.touch_record_lock:
                self.touch_record_process = None

        gestures = recorder.finish(time.monotonic()) if recorder is not None else []
        screen_size = recorder.screen_size if recorder is not None else None
        self.after(0, lambda: self._finish_touch_recording(name, screen_size, gestures, error))

    @staticmethod
    def _gesture_input_text(gesture: dict[str, object]) -> str:
        kind = str(gesture["type"])
        duration = int(gesture.get("duration_ms", 1))
        if kind == "tap":
            return f"input touchscreen tap {gesture['x']} {gesture['y']}"
        if kind == "double_tap":
            return (
                f"input touchscreen tap {gesture['x']} {gesture['y']}; sleep {int(gesture['gap_ms']) / 1000:.3f}; "
                f"input touchscreen tap {gesture['x']} {gesture['y']}"
            )
        if kind == "long_press":
            return f"input touchscreen swipe {gesture['x']} {gesture['y']} {gesture['x']} {gesture['y']} {duration}"
        if kind == "swipe":
            return (
                f"input touchscreen swipe {gesture['x1']} {gesture['y1']} "
                f"{gesture['x2']} {gesture['y2']} {duration}"
            )
        first = (
            f"input touchscreen swipe {gesture['p1x1']} {gesture['p1y1']} "
            f"{gesture['p1x2']} {gesture['p1y2']} {duration}"
        )
        second = (
            f"input touchscreen swipe {gesture['p2x1']} {gesture['p2y1']} "
            f"{gesture['p2x2']} {gesture['p2y2']} {duration}"
        )
        return f"{first} & {second} & wait"

    def _finish_touch_recording(
        self,
        name: str,
        screen_size: tuple[int, int] | None,
        gestures: list[dict[str, object]],
        error: str,
    ) -> None:
        self.touch_recording = False
        self.touch_record_stop_event.set()
        self.touch_record_button.configure(state="normal")
        self.touch_replay_button.configure(state="normal")
        self.touch_stop_button.configure(state="disabled")
        if screen_size is None:
            self.touch_status_var.set(f"Record failed: {error or 'No screen information was captured.'}")
            return
        if not gestures:
            self.touch_status_var.set(f"No complete touch gesture was captured. {error}".strip())
            return
        now = datetime.now().isoformat(timespec="seconds")
        for gesture in gestures:
            gesture["command"] = self._gesture_input_text(gesture)
        raw_profile = {
            "name": name,
            "screen_width": screen_size[0],
            "screen_height": screen_size[1],
            "created_at": self.gesture_store.profiles.get(name, {}).get("created_at", now),
            "updated_at": now,
            "gestures": gestures,
        }
        try:
            profile = GestureProfileStore.validate_profile(raw_profile)
            self.gesture_store.profiles[name] = profile
            self.gesture_store.save()
        except (OSError, ValueError) as save_error:
            self.touch_status_var.set(f"Captured gestures but could not save the profile: {save_error}")
            return
        self._refresh_touch_profile_combo(name)
        self.touch_profile_name_var.set(name)
        suffix = f" Warning: {error}" if error else ""
        self.touch_status_var.set(f"Saved '{name}': {len(gestures)} input command(s).{suffix}")
        preview = gestures[:50]
        command_lines = "\n".join(
            f"  {int(gesture['offset_ms']) / 1000:8.3f}s  $ {gesture['command']}" for gesture in preview
        )
        if len(gestures) > len(preview):
            command_lines += f"\n  … {len(gestures) - len(preview)} more command(s) saved in {GESTURE_PROFILE_FILE.name}"
        self._append_output(
            f"Recorded touch profile '{name}' with {len(gestures)} command(s):\n{command_lines}\n"
        )

    def _selected_replay_speed(self) -> float:
        try:
            return float(self.replay_speed_var.get().rstrip("x"))
        except ValueError:
            return 1.0

    def replay_saved_touch_profile(self) -> None:
        name = self.touch_profile_var.get()
        profile = self.gesture_store.profiles.get(name)
        if profile is None:
            self.touch_status_var.set("Select a saved touch profile to replay.")
            return
        gestures = [dict(item) for item in profile["gestures"]]  # type: ignore[index]
        if not gestures:
            self.touch_status_var.set("The selected profile contains no commands.")
            return
        expected_size = (int(profile["screen_width"]), int(profile["screen_height"]))

        # Dry-run preview: show the full plan, then let the user replay at the
        # selected speed, at a slow 0.25x pace, or not at all.
        speed = self._selected_replay_speed()
        total_ms = max(int(g["offset_ms"]) + int(g.get("duration_ms", 1)) for g in gestures)
        preview = gestures[:50]
        plan_lines = "\n".join(
            f"  {int(gesture['offset_ms']) / 1000:8.3f}s  [{gesture['type']}]  {gesture.get('command', '')}"
            for gesture in preview
        )
        if len(gestures) > len(preview):
            plan_lines += f"\n  … {len(gestures) - len(preview)} more command(s) in {GESTURE_PROFILE_FILE.name}"
        self._append_output(
            f"Replay plan for '{name}': {len(gestures)} command(s), "
            f"about {total_ms / 1000:.1f}s at {speed}x:\n{plan_lines}\n"
        )

        message = (
            f"Replay '{name}' on the connected device?\n\n"
            f"{len(gestures)} command(s), about {total_ms / 1000:.1f}s at {speed}x.\n"
            f"Recorded on a {expected_size[0]}×{expected_size[1]} screen; replay is cancelled "
            "if the current screen size differs.\n\n"
            f"Yes — replay at {speed}x\n"
            "No — dry run at 0.25x (slow, easier to follow)\n"
            "Cancel — do nothing"
        )
        choice = messagebox.askyesnocancel("Replay touch profile?", message, parent=self)
        if choice is None:
            self.touch_status_var.set("Replay cancelled.")
            return
        if not choice:
            speed = 0.25
            self.replay_speed_var.set("0.25x")
            self._append_output("Dry run: replaying at 0.25x.\n")

        self.replay_stop_event.clear()
        self.touch_record_button.configure(state="disabled")
        self.touch_replay_button.configure(state="disabled")
        self.touch_stop_button.configure(state="normal")
        self.touch_status_var.set("Safety check: verifying the connected device and screen size…")
        threading.Thread(
            target=self._touch_replay_worker,
            args=(name, expected_size, gestures, self._adb_base(), speed),
            daemon=True,
        ).start()

    def _touch_replay_worker(
        self,
        name: str,
        expected_size: tuple[int, int],
        gestures: list[dict[str, object]],
        adb_base: list[str],
        speed: float = 1.0,
    ) -> None:
        temp_path = Path(tempfile.gettempdir()) / f"ccp_touch_replay_{os.getpid()}_{threading.get_ident()}.png"
        remote_path = f"/data/local/tmp/ccp_touch_replay_{os.getpid()}_{threading.get_ident()}.png"
        ok, message = self._capture_png_to_path(adb_base, remote_path, temp_path)
        actual_size = self._png_dimensions(temp_path) if ok else None
        temp_path.unlink(missing_ok=True)
        if not ok:
            self.after(0, lambda: self._finish_touch_replay(f"Replay cancelled: {message}"))
            return
        if actual_size != expected_size:
            actual_text = f"{actual_size[0]}×{actual_size[1]}" if actual_size else "unknown"
            self.after(
                0,
                lambda: self._finish_touch_replay(
                    f"Replay cancelled for safety: profile is {expected_size[0]}×{expected_size[1]}, screen is {actual_text}."
                ),
            )
            return
        started = time.monotonic()
        for index, gesture in enumerate(gestures, start=1):
            target = started + (int(gesture["offset_ms"]) / speed) / 1000
            if self.replay_stop_event.wait(max(0.0, target - time.monotonic())):
                self.after(0, lambda: self._finish_touch_replay("Touch replay stopped."))
                return
            scaled_duration = max(1, round(int(gesture.get("duration_ms", 1)) / speed))
            success, error = self._run_replay_process(
                self._gesture_adb_command(adb_base, gesture, scaled_duration), scaled_duration + 12_000
            )
            if not success:
                message = "Touch replay stopped." if self.replay_stop_event.is_set() else f"Replay failed at command {index}: {error}"
                self.after(0, lambda text=message: self._finish_touch_replay(text))
                return
        elapsed = time.monotonic() - started
        self.after(0, lambda: self._finish_touch_replay(f"Completed '{name}': {len(gestures)} command(s) in {elapsed:.3f}s."))

    def _finish_touch_replay(self, message: str) -> None:
        self.replay_stop_event.set()
        self.touch_record_button.configure(state="normal")
        self.touch_replay_button.configure(state="normal")
        self.touch_stop_button.configure(state="disabled")
        self.touch_status_var.set(message)
        self._append_output(message + "\n")

    def _capture_png_to_path(
        self, adb_base: list[str], remote_path: str, local_path: Path
    ) -> tuple[bool, str]:
        try:
            local_path.parent.mkdir(parents=True, exist_ok=True)
            capture = self._run_process_for_screenshot(adb_base + ["shell", "screencap", "-p", remote_path])
            if capture.returncode != 0:
                return False, capture.stderr.strip() or capture.stdout.strip() or "Device screenshot failed."
            pull = self._run_process_for_screenshot(adb_base + ["pull", remote_path, str(local_path)])
            self._run_process_for_screenshot(adb_base + ["shell", "rm", "-f", remote_path], timeout=8)
            if pull.returncode != 0:
                return False, pull.stderr.strip() or pull.stdout.strip() or "Could not pull the device screenshot."
            if not self._is_valid_png(local_path):
                return False, "The device returned an invalid screenshot."
            return True, "OK"
        except FileNotFoundError:
            return False, "adb not found. Set the full ADB path in the main window."
        except subprocess.TimeoutExpired:
            return False, "Screenshot timeout. Check the device connection and authorization."
        except OSError as error:
            return False, f"Screenshot failed: {error}"

    @staticmethod
    def _png_dimensions(path: Path) -> tuple[int, int] | None:
        try:
            with path.open("rb") as file:
                header = file.read(24)
            if len(header) != 24 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
                return None
            return struct.unpack(">II", header[16:24])
        except (OSError, struct.error):
            return None

    def stop_gesture_replay(self, silent: bool = False) -> None:
        self.replay_stop_event.set()
        with self.replay_process_lock:
            process = self.replay_process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
        if not silent:
            self.touch_status_var.set("Stopping touch replay…")

    @staticmethod
    def _gesture_adb_command(
        adb_base: list[str], gesture: dict[str, object], duration_override: int | None = None
    ) -> list[str]:
        kind = str(gesture["type"])
        if duration_override is not None:
            duration = max(1, int(duration_override))
        else:
            duration = max(1, int(gesture.get("duration_ms", 1)))
        if kind == "tap":
            return adb_base + ["shell", "input", "touchscreen", "tap", str(gesture["x"]), str(gesture["y"])]
        if kind == "double_tap":
            gap_seconds = int(gesture["gap_ms"]) / 1000
            x, y = int(gesture["x"]), int(gesture["y"])
            script = f"input touchscreen tap {x} {y}; sleep {gap_seconds:.3f}; input touchscreen tap {x} {y}"
            return adb_base + ["shell", "sh", "-c", script]
        if kind == "long_press":
            x, y = str(gesture["x"]), str(gesture["y"])
            return adb_base + ["shell", "input", "touchscreen", "swipe", x, y, x, y, str(duration)]
        if kind == "swipe":
            return adb_base + [
                "shell", "input", "touchscreen", "swipe",
                str(gesture["x1"]), str(gesture["y1"]), str(gesture["x2"]), str(gesture["y2"]), str(duration),
            ]
        first = (
            f"input touchscreen swipe {int(gesture['p1x1'])} {int(gesture['p1y1'])} "
            f"{int(gesture['p1x2'])} {int(gesture['p1y2'])} {duration}"
        )
        second = (
            f"input touchscreen swipe {int(gesture['p2x1'])} {int(gesture['p2y1'])} "
            f"{int(gesture['p2x2'])} {int(gesture['p2y2'])} {duration}"
        )
        return adb_base + ["shell", "sh", "-c", f"{first} & {second} & wait"]

    def _run_replay_process(self, cmd: list[str], timeout_ms: int) -> tuple[bool, str]:
        try:
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                **subprocess_no_window_options(),
            )
            with self.replay_process_lock:
                self.replay_process = process
            try:
                stdout, stderr = process.communicate(timeout=max(1.0, timeout_ms / 1000))
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                return False, "ADB gesture command timed out."
            if process.returncode != 0:
                return False, stderr.strip() or stdout.strip() or f"ADB exited with code {process.returncode}."
            return True, "OK"
        except FileNotFoundError:
            return False, "adb not found."
        except OSError as error:
            return False, str(error)
        finally:
            with self.replay_process_lock:
                self.replay_process = None

    def _apply_window_mode(self) -> None:
        is_topmost = bool(self.always_on_top_var.get())

        # Keep the panel floating above Android Studio / Emulator when enabled.
        self.attributes("-topmost", is_topmost)

        # Windows-only: make the panel look like a small floating tool window.
        if sys.platform.startswith("win"):
            try:
                self.attributes("-toolwindow", True)
            except tk.TclError:
                pass

        if is_topmost:
            self.lift()

    def _load_icon(self, key: str) -> tk.PhotoImage | None:
        icon_path = APP_DIR / ICONS[key]
        if not icon_path.exists():
            return None
        image = tk.PhotoImage(file=str(icon_path))
        max_dim = max(image.width(), image.height())
        factor = max(1, round(max_dim / 36))
        if factor > 1:
            image = image.subsample(factor, factor)
        self.icons[key] = image
        return image

    def _add_icon_button(self, parent: ttk.Frame, key: str, row: int, column: int) -> None:
        icon = self._load_icon(key)

        button_kwargs: dict[str, object] = {
            "text": "" if icon else ACTION_NAMES[key],
            "image": icon,
            "compound": "center" if icon else "none",
            "style": "Icon.TButton",
        }
        if key == "screenshot":
            button_kwargs["command"] = self.take_screenshot

        button = ttk.Button(parent, **button_kwargs)
        button.grid(row=row, column=column, sticky="nsew", padx=3, pady=3, ipadx=0, ipady=0)
        button.configure(width=4)
        self.panel_buttons[key] = button

        if key in KEY_CODES or key in ROTARY_KEYS:
            button.bind("<ButtonPress-1>", lambda _e, k=key: self._on_panel_button_press(k))
            button.bind("<ButtonRelease-1>", lambda _e, k=key: self._on_panel_button_release(k))
            button.bind("<KeyPress-space>", lambda _e, k=key: self._on_panel_button_press(k))
            button.bind("<KeyRelease-space>", lambda _e, k=key: self._on_panel_button_release(k))
            button.bind("<KeyPress-Return>", lambda _e, k=key: self._on_panel_button_press(k))
            button.bind("<KeyRelease-Return>", lambda _e, k=key: self._on_panel_button_release(k))

        self._add_tooltip(button, TOOLTIPS[key])

    def _add_tooltip(self, widget: tk.Widget, text: str) -> None:
        tooltip: dict[str, tk.Toplevel | None] = {"window": None}

        def show(_: tk.Event) -> None:
            if tooltip["window"] is not None:
                return
            x = widget.winfo_rootx() + 10
            y = widget.winfo_rooty() + widget.winfo_height() + 3
            window = tk.Toplevel(widget)
            window.wm_overrideredirect(True)
            window.wm_geometry(f"+{x}+{y}")
            try:
                window.attributes("-topmost", True)
            except tk.TclError:
                pass
            label = tk.Label(window, text=text, bg="#303030", fg="#eeeeee", padx=6, pady=3, font=("Segoe UI", 8))
            label.pack()
            tooltip["window"] = window

        def hide(_: tk.Event) -> None:
            window = tooltip["window"]
            if window is not None:
                window.destroy()
                tooltip["window"] = None

        widget.bind("<Enter>", show, add="+")
        widget.bind("<Leave>", hide, add="+")
        widget.bind("<ButtonPress>", hide, add="+")

    def _adb_base(self) -> list[str]:
        adb = self.adb_path_var.get().strip() or "adb"
        serial = self.serial_var.get().strip()
        base = [adb]
        if serial:
            base.extend(["-s", serial])
        return base

    def _resolve_command_file_path(self) -> Path:
        primary = APP_DIR / CUSTOM_COMMAND_PRIMARY_FILE
        fallback = APP_DIR / CUSTOM_COMMAND_FALLBACK_FILE
        if primary.exists():
            return primary
        if fallback.exists():
            return fallback
        return primary

    def _ensure_command_file(self) -> None:
        if self.command_file_path.exists():
            return
        self.command_file_path.write_text(SAMPLE_COMMANDS_TEXT, encoding="utf-8")

    def _load_custom_commands(self, show_log: bool) -> None:
        self.command_file_path = self._resolve_command_file_path()
        self.command_file_name_var.set(self.command_file_path.name)
        try:
            self._ensure_command_file()
            lines = self.command_file_path.read_text(encoding="utf-8").splitlines()
            commands = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
            self.custom_commands = commands
            self.custom_command_combo.configure(values=commands)
            if commands:
                current = self.custom_command_var.get().strip()
                if current not in commands:
                    self.custom_command_var.set(commands[0])
            else:
                self.custom_command_var.set("")
            if show_log:
                self._append_output(f"Loaded {len(commands)} custom command(s) from {self.command_file_path.name}.\n")
        except OSError as error:
            self.custom_commands = []
            self.custom_command_combo.configure(values=[])
            self.custom_command_var.set("")
            if show_log:
                self._append_output(f"Failed to read {self.command_file_path.name}: {error}\n")

    @staticmethod
    def _looks_like_adb_executable(token: str) -> bool:
        normalized = token.strip('"').replace("\\", "/")
        name = normalized.rsplit("/", 1)[-1].lower()
        return name in {"adb", "adb.exe"}

    def _build_custom_command(self, command_line: str) -> list[str]:
        try:
            tokens = shlex.split(command_line, comments=False, posix=True)
        except ValueError as error:
            raise ValueError(f"Invalid command syntax: {error}") from error

        if not tokens:
            raise ValueError("No command selected.")

        if self._looks_like_adb_executable(tokens[0]):
            adb = self.adb_path_var.get().strip() or tokens[0]
            rest = tokens[1:]
            if rest and rest[0] == "devices":
                # 'adb devices' should list every device, so it should not be narrowed by -s SERIAL.
                return [adb] + rest
            base = [adb]
            serial = self.serial_var.get().strip()
            if serial:
                base.extend(["-s", serial])
            return base + rest

        return tokens

    def run_selected_custom_command(self) -> None:
        command_line = self.custom_command_var.get().strip()
        if not command_line:
            self._append_output("No custom command selected. Edit comands.txt, then click Reload.\n")
            return

        try:
            cmd = self._build_custom_command(command_line)
        except ValueError as error:
            self._append_output(str(error) + "\n")
            return

        if not self._confirm_risky_command(cmd):
            return
        self._run_command_async(cmd, f"Custom: {command_line}", repeat=1, delay_ms=0, timeout=45)

    def _confirm_risky_command(self, cmd: list[str]) -> bool:
        """Ask before destructive commands; log a caution for disruptive ones."""
        level, patterns = assess_command_risk(cmd)
        if level == "none":
            return True
        unique = ", ".join(sorted(set(patterns)))
        if level == "high":
            message = (
                f"This command matched dangerous pattern(s): {unique}\n\n"
                f"{' '.join(cmd)}\n\n"
                "It may delete data or put the device in a state that is hard to undo.\n"
                "Run it anyway?"
            )
            if not messagebox.askokcancel("Dangerous command", message, icon="warning", parent=self):
                self._append_output(f"Cancelled for safety (matched: {unique}).\n")
                return False
            return True
        self._append_output(f"⚠ Caution: matched disruptive pattern(s): {unique}. Running anyway.\n")
        return True

    @staticmethod
    def parse_macro_line(line: str) -> tuple[str, list[str]] | None:
        """Parse a 'Name :: step ;; wait 500 ;; step' line into (name, steps)."""
        if not line.strip() or line.lstrip().startswith("#"):
            return None
        if "::" not in line:
            raise ValueError(f"Macro line is missing the '::' separator: {line.strip()}")
        name, _, rest = line.partition("::")
        name = " ".join(name.strip().split())
        steps = [part.strip() for part in rest.split(";;") if part.strip()]
        if not name:
            raise ValueError("A macro name is empty.")
        if not steps:
            raise ValueError(f"Macro '{name}' has no steps.")
        return name, steps

    @staticmethod
    def parse_macro_wait(step: str) -> int | None:
        """Return the milliseconds of a 'wait <ms>' macro step, or None."""
        parts = step.split()
        if not parts or parts[0].lower() != "wait":
            return None
        if len(parts) != 2 or not parts[1].isdigit():
            raise ValueError(f"Invalid wait step '{step}'. Use 'wait <milliseconds>'.")
        return int(parts[1])

    def _load_macros(self, show_log: bool) -> None:
        try:
            if not self.macro_file_path.exists():
                self.macro_file_path.write_text(SAMPLE_MACROS_TEXT, encoding="utf-8")
            macros: dict[str, list[str]] = {}
            errors: list[str] = []
            for line in self.macro_file_path.read_text(encoding="utf-8").splitlines():
                try:
                    parsed = self.parse_macro_line(line)
                except ValueError as error:
                    errors.append(f"{MACRO_FILE}: {error}")
                    continue
                if parsed is None:
                    continue
                name, steps = parsed
                if name in macros:
                    errors.append(f"{MACRO_FILE}: duplicate macro '{name}', the last definition wins.")
                macros[name] = steps
            self.macros = macros
            self.macro_combo.configure(values=list(macros))
            if self.macro_var.get().strip() not in macros:
                self.macro_var.set(next(iter(macros), ""))
            if show_log:
                self._append_output(f"Loaded {len(macros)} macro(s) from {MACRO_FILE}.\n")
                for error in errors:
                    self._append_output(error + "\n")
        except OSError as error:
            self.macros = {}
            self.macro_combo.configure(values=[])
            self.macro_var.set("")
            if show_log:
                self._append_output(f"Failed to read {MACRO_FILE}: {error}\n")

    def _reload_command_files(self) -> None:
        self._load_custom_commands(show_log=True)
        self._load_macros(show_log=True)

    def run_selected_macro(self) -> None:
        name = self.macro_var.get()
        steps = self.macros.get(name)
        if not steps:
            self._append_output(f"No macro selected. Edit {MACRO_FILE}, then click Reload.\n")
            return
        if self.macro_running:
            self._append_output("A macro is already running. Use STOP ALL (Esc) to stop it first.\n")
            return

        # Build every step on the UI thread so macro workers never touch widgets.
        plan: list[tuple[str, list[str] | None, int]] = []  # (step text, built command, wait ms)
        try:
            for step in steps:
                wait_ms = self.parse_macro_wait(step)
                if wait_ms is not None:
                    plan.append((step, None, wait_ms))
                else:
                    plan.append((step, self._build_custom_command(step), 0))
        except ValueError as error:
            self._append_output(f"Macro '{name}' could not start: {error}\n")
            return

        dangerous = [
            (index, step)
            for index, (step, cmd, _) in enumerate(plan, start=1)
            if cmd is not None and assess_command_risk(cmd)[0] == "high"
        ]
        if dangerous:
            listing = "\n".join(f"  {index}. {step}" for index, step in dangerous)
            message = (
                f"Macro '{name}' contains dangerous step(s):\n\n{listing}\n\n"
                "They may delete data or put the device in a state that is hard to undo.\n"
                "Run the macro anyway?"
            )
            if not messagebox.askokcancel("Dangerous macro steps", message, icon="warning", parent=self):
                self._append_output(f"Cancelled macro '{name}' for safety.\n")
                return
        for index, (step, cmd, _) in enumerate(plan, start=1):
            if cmd is not None and assess_command_risk(cmd)[0] == "medium":
                self._append_output(f"⚠ Caution: macro step {index} is disruptive: {step}\n")

        self.macro_running = True
        self.macro_run_button.configure(state="disabled")
        self._append_output(f"\n▶ Macro: {name} ({len(plan)} step(s))\n")
        threading.Thread(target=self._macro_worker, args=(name, plan), daemon=True).start()

    def _macro_worker(self, name: str, plan: list[tuple[str, list[str] | None, int]]) -> None:
        outputs: list[str] = []
        generation = self._command_generation()
        total = len(plan)
        stopped_message = f"Macro '{name}' stopped by emergency stop."
        for index, (step, cmd, wait_ms) in enumerate(plan, start=1):
            if generation != self.command_stop_generation:
                outputs.append(stopped_message)
                break
            if cmd is None:
                deadline = time.monotonic() + wait_ms / 1000
                while time.monotonic() < deadline and generation == self.command_stop_generation:
                    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
                if generation != self.command_stop_generation:
                    outputs.append(stopped_message)
                    break
                continue
            outputs.append(f"[{index}/{total}] $ {step}")
            lines, failed, stopped = self._run_tracked_command(cmd, 45, generation)
            outputs.extend(lines)
            if stopped:
                outputs.append(stopped_message)
                break
            if failed:
                outputs.append(f"Macro '{name}' aborted at step {index}.")
                break
        else:
            outputs.append(f"Macro '{name}' finished.")

        def finish() -> None:
            self.macro_running = False
            self.macro_run_button.configure(state="normal")
            self._append_output("\n".join(outputs) + "\n")

        self.after(0, finish)

    @staticmethod
    def _parse_adb_devices(output: str) -> list[tuple[str, str]]:
        """Parse `adb devices` output into (serial, state) pairs.

        Lines that are not a serial followed by a state (header, daemon notes)
        are ignored.
        """
        devices: list[tuple[str, str]] = []
        for line in output.splitlines():
            line = line.strip()
            if not line or line.startswith("List of devices") or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) >= 2:
                devices.append((parts[0], parts[1]))
        return devices

    def _remember_selected_serial(self) -> None:
        serial = self.serial_var.get().strip()
        if not serial:
            return
        try:
            self.settings_store.set_last_serial(serial)
        except OSError:
            pass

    def _startup_device_check(self) -> None:
        self.last_command_var.set("Detecting connected ADB device…")
        self.check_devices(auto=True)
        self._schedule_device_poll()

    def _schedule_device_poll(self) -> None:
        self._cancel_device_poll()
        self._device_poll_after_id = self.after(DEVICE_AUTO_POLL_INTERVAL_MS, self._device_poll_tick)

    def _cancel_device_poll(self) -> None:
        if self._device_poll_after_id is not None:
            try:
                self.after_cancel(self._device_poll_after_id)
            except tk.TclError:
                pass
            self._device_poll_after_id = None

    def _device_poll_tick(self) -> None:
        self._device_poll_after_id = None
        if not self._device_check_in_flight:
            self.check_devices(auto=True)
        self._schedule_device_poll()

    def _can_update_idle_status(self) -> bool:
        return (
            not self.video_recording
            and not self.logcat_recording
            and not self.touch_recording
            and not self.macro_running
            and not self.physical_keys.pressed_keys
            and self._held_rotary_key is None
        )

    def check_devices(self, auto: bool = False) -> None:
        if auto and self._device_check_in_flight:
            return
        self._device_check_in_flight = True
        cmd = [self.adb_path_var.get().strip() or "adb", "devices"]
        if not auto:
            self.last_command_var.set(" ".join(cmd))
            self._append_output(f"\n▶ Check devices\n$ {' '.join(cmd)}\n")
        threading.Thread(target=self._devices_worker, args=(cmd, auto), daemon=True).start()

    def _devices_worker(self, cmd: list[str], auto: bool = False) -> None:
        try:
            completed = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
                **subprocess_no_window_options(),
            )
        except FileNotFoundError:
            def on_missing() -> None:
                self._device_check_in_flight = False
                if not auto or self._last_seen_devices is None:
                    self._last_seen_devices = []
                    self._append_output("adb not found. Set the full adb path or add adb to PATH.\n")
                    if self._can_update_idle_status():
                        self.last_command_var.set("adb not found")

            try:
                self.after(0, on_missing)
            except tk.TclError:
                pass
            return
        except subprocess.TimeoutExpired:
            def on_timeout() -> None:
                self._device_check_in_flight = False
                if not auto:
                    self._append_output("adb devices timed out.\n")

            try:
                self.after(0, on_timeout)
            except tk.TclError:
                pass
            return
        except OSError as error:
            def on_error(err: OSError = error) -> None:
                self._device_check_in_flight = False
                if not auto:
                    self._append_output(f"adb devices failed: {err}\n")

            try:
                self.after(0, on_error)
            except tk.TclError:
                pass
            return

        devices = self._parse_adb_devices(completed.stdout)
        lines = [f"{serial:<32} {state}" for serial, state in devices]
        if completed.stderr.strip():
            lines.append(completed.stderr.strip())
        if not lines:
            lines = ["No devices found."]
        ready = [serial for serial, state in devices if state == "device"]

        def apply() -> None:
            self._device_check_in_flight = False
            first_scan = self._last_seen_devices is None
            changed = devices != self._last_seen_devices
            self._last_seen_devices = list(devices)

            self.serial_combo.configure(values=[serial for serial, _ in devices])
            current_serial = self.serial_var.get().strip()
            preferred = select_preferred_serial(devices, current_serial, self.settings_store.last_serial)
            serial_changed = preferred is not None and preferred != current_serial
            if serial_changed and preferred is not None:
                self.serial_var.set(preferred)
                try:
                    self.settings_store.set_last_serial(preferred)
                except OSError:
                    pass

            if not auto:
                if serial_changed and preferred is not None:
                    self._append_output(f"Serial set to '{preferred}'.\n")
                self._append_output("\n".join(lines) + "\n")
                if devices and not ready:
                    self._append_output(
                        "No device is in the 'device' state: accept the USB debugging prompt "
                        "(unauthorized) or reconnect the device (offline).\n"
                    )
                if preferred is not None and self._can_update_idle_status():
                    self.last_command_var.set(f"Connected: {preferred}")
                return

            # Auto-detect mode: only log when device status actually changes or on startup.
            if not changed and not first_scan:
                return
            if preferred is not None:
                if serial_changed or first_scan:
                    extra = f" ({len(ready)} ready)" if len(ready) > 1 else ""
                    self._append_output(f"Auto-connected to device '{preferred}'{extra}.\n")
                if self._can_update_idle_status():
                    self.last_command_var.set(f"Connected: {preferred}")
            elif devices:
                self._append_output("\n".join(lines) + "\n")
                self._append_output(
                    "No device is in the 'device' state: accept the USB debugging prompt "
                    "(unauthorized) or reconnect the device (offline).\n"
                )
                if self._can_update_idle_status():
                    self.last_command_var.set("Device not ready (unauthorized/offline)")
            else:
                if not first_scan:
                    self._append_output("Device disconnected. Waiting for an ADB device…\n")
                if self._can_update_idle_status():
                    self.last_command_var.set("Waiting for ADB device…")

        try:
            self.after(0, apply)
        except tk.TclError:
            pass

    def _read_repeat(self) -> int:
        try:
            return max(1, int(self.repeat_var.get()))
        except (tk.TclError, ValueError):
            return 1

    def _read_delay_ms(self) -> int:
        try:
            return max(0, int(self.delay_ms_var.get()))
        except (tk.TclError, ValueError):
            return 0

    def _set_button_held_style(self, key: str, held: bool) -> None:
        button = self.panel_buttons.get(key)
        if button is not None:
            try:
                button.configure(style="Held.TButton" if held else "Icon.TButton")
            except tk.TclError:
                pass

    def _on_panel_button_press(self, key: str) -> None:
        if self._read_repeat() > 1:
            self.send_rotary_command(key)
            return

        if key in KEY_CODES:
            if self.physical_keys.press(key, self._adb_base()):
                self._set_button_held_style(key, True)
                self._schedule_hold_status_tick()
            return

        if key in ROTARY_KEYS:
            if self._held_rotary_key == key:
                return
            self._stop_rotary_hold()
            self._held_rotary_key = key
            self._set_button_held_style(key, True)
            self._dispatch_rotary_hold_step(key)
            self._rotary_hold_after_id = self.after(
                ROTARY_HOLD_INITIAL_DELAY_MS,
                lambda k=key: self._rotary_hold_tick(k),
            )

    def _on_panel_button_release(self, key: str) -> None:
        if key in KEY_CODES:
            if self.physical_keys.release(key) is not None:
                self._set_button_held_style(key, False)
                if not self.physical_keys.pressed_keys:
                    self._cancel_hold_status_tick()
            return

        if key in ROTARY_KEYS and self._held_rotary_key == key:
            self._stop_rotary_hold()

    def _release_all_held_buttons(self, reason: str | None = None) -> None:
        self._stop_rotary_hold()
        released = self.physical_keys.release_all(reason=reason)
        for key in released:
            self._set_button_held_style(key, False)
        self._cancel_hold_status_tick()

    def _schedule_hold_status_tick(self) -> None:
        if self._hold_status_after_id is not None:
            return
        self._hold_status_after_id = self.after(100, self._update_hold_status_tick)

    def _cancel_hold_status_tick(self) -> None:
        if self._hold_status_after_id is not None:
            try:
                self.after_cancel(self._hold_status_after_id)
            except tk.TclError:
                pass
            self._hold_status_after_id = None

    def _update_hold_status_tick(self) -> None:
        self._hold_status_after_id = None
        keys = self.physical_keys.pressed_keys
        if not keys:
            return
        now = time.monotonic()
        parts: list[str] = []
        for key in keys:
            started = self.physical_keys.pressed_since(key)
            elapsed_ms = max(0, round((now - started) * 1000)) if started is not None else 0
            tag = " — long press" if elapsed_ms >= LONG_PRESS_THRESHOLD_MS else ""
            parts.append(f"{ACTION_NAMES.get(key, key)} ({elapsed_ms / 1000:.1f}s{tag})")
        self.last_command_var.set(f"● Holding {', '.join(parts)} — release to send UP")
        self._hold_status_after_id = self.after(100, self._update_hold_status_tick)

    def _stop_rotary_hold(self) -> None:
        if self._rotary_hold_after_id is not None:
            try:
                self.after_cancel(self._rotary_hold_after_id)
            except tk.TclError:
                pass
            self._rotary_hold_after_id = None
        if self._held_rotary_key is not None:
            self._set_button_held_style(self._held_rotary_key, False)
            self._held_rotary_key = None

    def _rotary_hold_tick(self, key: str) -> None:
        self._rotary_hold_after_id = None
        if self._held_rotary_key != key:
            return
        self._dispatch_rotary_hold_step(key, is_repeat=True)
        interval_ms = max(ROTARY_HOLD_MIN_INTERVAL_MS, self._read_delay_ms())
        self._rotary_hold_after_id = self.after(interval_ms, lambda k=key: self._rotary_hold_tick(k))

    def _dispatch_rotary_hold_step(self, key: str, is_repeat: bool = False) -> None:
        with self._rotary_hold_lock:
            if is_repeat and self._rotary_hold_in_flight > 0:
                return
            self._rotary_hold_in_flight += 1
        cmd = self._adb_base() + COMMANDS[key]
        self.last_command_var.set(" ".join(cmd))
        self._append_output(f"\n▶ {ACTION_NAMES[key]}\n$ {' '.join(cmd)}\n")
        threading.Thread(target=self._rotary_hold_step_worker, args=(cmd,), daemon=True).start()

    def _rotary_hold_step_worker(self, cmd: list[str]) -> None:
        generation = self._command_generation()
        try:
            lines, _, stopped = self._run_tracked_command(cmd, 12.0, generation)
        finally:
            with self._rotary_hold_lock:
                self._rotary_hold_in_flight = max(0, self._rotary_hold_in_flight - 1)
        if stopped:
            self._append_output_threadsafe("Stopped by emergency stop.\n")
        else:
            self._append_output_threadsafe(("\n".join(lines) if lines else "OK") + "\n")

    def send_rotary_command(self, key: str) -> None:
        repeat = self._read_repeat()
        delay_ms = self._read_delay_ms()
        cmd = self._adb_base() + COMMANDS[key]
        self._run_command_async(cmd, ACTION_NAMES[key], repeat=repeat, delay_ms=delay_ms)

    def _resolved_output_dir(self) -> Path:
        return resolve_output_dir(self.output_dir_var.get(), self.settings_store.default_output_dir)

    def _commit_output_dir_entry(self, show_log: bool = False) -> Path:
        resolved = self._resolved_output_dir()
        self.output_dir_var.set(str(resolved))
        changed = resolved != self.settings_store.output_dir
        try:
            self.settings_store.set_output_dir(str(resolved))
        except OSError as error:
            self._append_output(f"Could not save default folder setting: {error}\n")
            return resolved
        if show_log or changed:
            self._append_output(f"Default save folder set to: {resolved}\n")
        return resolved

    def choose_output_dir(self) -> None:
        current = self._resolved_output_dir()
        initial_dir = current if current.exists() else DEFAULT_OUTPUT_DIR
        selected = filedialog.askdirectory(
            initialdir=str(initial_dir),
            title="Choose default folder for screenshots and videos",
            parent=self,
        )
        if not selected:
            return
        self.output_dir_var.set(str(Path(selected)))
        self._commit_output_dir_entry(show_log=True)

    def open_output_dir(self) -> None:
        folder = self._commit_output_dir_entry(show_log=False)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if sys.platform.startswith("win"):
                os.startfile(str(folder))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
        except OSError as error:
            self._append_output(f"Could not open folder '{folder}': {error}\n")

    def toggle_video_recording(self) -> None:
        if self.video_recording:
            self.stop_video_recording()
        else:
            self.start_video_recording()

    def start_video_recording(self) -> None:
        if self.video_recording:
            return
        output_dir = self._commit_output_dir_entry(show_log=False)
        adb_base = self._adb_base()
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"aaos_video_{timestamp}.mp4"
        local_path = output_dir / filename
        remote_mp4 = f"/data/local/tmp/{filename}"
        remote_pid = f"/data/local/tmp/aaos_video_{timestamp}.pid"

        self.video_recording = True
        self.video_record_stop_event.clear()
        self._video_record_meta = (adb_base, remote_pid)
        self._video_record_started_at = time.monotonic()
        self.video_record_button.configure(text="■ Stop", style="Record.TButton")
        self.last_command_var.set("● Recording video (00:00) — click Stop to save")
        self._append_output(
            "\n▶ Screen record\n"
            f"$ {' '.join(adb_base + ['shell', 'screenrecord', remote_mp4])}\n"
            f"Saving to: {local_path}\n"
        )
        self._schedule_video_status_tick()
        threading.Thread(
            target=self._video_record_worker,
            args=(adb_base, remote_mp4, remote_pid, local_path),
            daemon=True,
        ).start()

    def stop_video_recording(self, silent: bool = False) -> None:
        if not self.video_recording:
            return
        self.video_record_stop_event.set()
        self._cancel_video_status_tick()
        meta = self._video_record_meta
        if not silent:
            self.last_command_var.set("Stopping video recording and pulling MP4…")
            self._append_output("Stopping screen recording (finalizing MP4)…\n")
        if meta is not None:
            adb_base, remote_pid = meta
            threading.Thread(
                target=self._send_video_stop_signal,
                args=(adb_base, remote_pid),
                daemon=True,
            ).start()

    def _send_video_stop_signal(self, adb_base: list[str], remote_pid: str) -> None:
        stop_cmd = build_screenrecord_stop_command(adb_base, remote_pid)
        try:
            self._run_process_for_screenshot(stop_cmd, timeout=8)
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            with self.video_record_lock:
                process = self.video_record_process
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass

    def _schedule_video_status_tick(self) -> None:
        self._cancel_video_status_tick()
        self._video_status_after_id = self.after(500, self._update_video_status_tick)

    def _cancel_video_status_tick(self) -> None:
        if self._video_status_after_id is not None:
            try:
                self.after_cancel(self._video_status_after_id)
            except tk.TclError:
                pass
            self._video_status_after_id = None

    def _update_video_status_tick(self) -> None:
        self._video_status_after_id = None
        if not self.video_recording or self._video_record_started_at is None:
            return
        elapsed = max(0, int(time.monotonic() - self._video_record_started_at))
        mins, secs = divmod(elapsed, 60)
        self.last_command_var.set(f"● Recording video ({mins:02d}:{secs:02d}) — click Stop to save")
        self._video_status_after_id = self.after(500, self._update_video_status_tick)

    def _video_record_worker(
        self, adb_base: list[str], remote_mp4: str, remote_pid: str, local_path: Path
    ) -> None:
        start_cmd = build_screenrecord_start_command(adb_base, remote_mp4, remote_pid)
        message = ""
        try:
            local_path.parent.mkdir(parents=True, exist_ok=True)
            process = subprocess.Popen(
                start_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                **subprocess_no_window_options(),
            )
            with self.video_record_lock:
                self.video_record_process = process

            stop_requested_at: float | None = None
            while process.poll() is None:
                if self.video_record_stop_event.is_set():
                    if stop_requested_at is None:
                        stop_requested_at = time.monotonic()
                    elif time.monotonic() - stop_requested_at > 6.0:
                        try:
                            process.terminate()
                        except OSError:
                            pass
                        break
                time.sleep(0.1)

            try:
                stdout, stderr = process.communicate(timeout=4)
            except subprocess.TimeoutExpired:
                process.kill()
                stdout, stderr = process.communicate()

            # Allow Android MediaMuxer a brief moment to close the file handle cleanly.
            time.sleep(0.25)

            pull = self._run_process_for_screenshot(adb_base + ["pull", remote_mp4, str(local_path)], timeout=60)
            self._run_process_for_screenshot(adb_base + ["shell", "rm", "-f", remote_mp4, remote_pid], timeout=8)

            if pull.returncode != 0:
                try:
                    local_path.unlink(missing_ok=True)
                except OSError:
                    pass
                detail = (stderr or stdout or pull.stderr or pull.stdout).strip()
                message = detail or f"Screen record failed (exit {process.returncode})."
            elif is_valid_mp4(local_path):
                message = f"Saved video to: {local_path}"
            else:
                try:
                    local_path.unlink(missing_ok=True)
                except OSError:
                    pass
                detail = (stderr or stdout).strip()
                message = detail or "Screen record failed. The pulled file was not a valid MP4."
        except FileNotFoundError:
            message = "adb not found. Set the full adb path or add adb to PATH."
        except subprocess.TimeoutExpired:
            message = "Video pull timed out. Check the emulator/device connection."
        except OSError as error:
            message = f"Screen record failed: {error}"
        finally:
            with self.video_record_lock:
                self.video_record_process = None
            try:
                self.after(0, lambda text=message: self._finish_video_recording(text))
            except tk.TclError:
                pass

    def _finish_video_recording(self, message: str) -> None:
        self.video_recording = False
        self._video_record_meta = None
        self._video_record_started_at = None
        self._cancel_video_status_tick()
        try:
            self.video_record_button.configure(text="Video", style="Icon.TButton")
            self.last_command_var.set(message)
            self._append_output(message + "\n")
        except tk.TclError:
            pass

    def toggle_logcat_recording(self) -> None:
        if self.logcat_recording:
            self.stop_logcat_recording()
        else:
            self.start_logcat_recording()

    def start_logcat_recording(self) -> None:
        if self.logcat_recording:
            return
        output_dir = self._commit_output_dir_entry(show_log=False)
        adb_base = self._adb_base()
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"aaos_logcat_{timestamp}.txt"
        local_path = output_dir / filename
        cmd = build_logcat_command(adb_base)

        self.logcat_recording = True
        self.logcat_record_stop_event.clear()
        self._logcat_record_started_at = time.monotonic()
        self.logcat_record_button.configure(text="■ Stop", style="Record.TButton")
        self.last_command_var.set("● Recording logcat (00:00) — click Stop to save")
        self._append_output(
            "\n▶ Logcat record\n"
            f"$ {' '.join(cmd)}\n"
            f"Saving to: {local_path}\n"
        )
        self._schedule_logcat_status_tick()
        threading.Thread(
            target=self._logcat_record_worker,
            args=(cmd, local_path),
            daemon=True,
        ).start()

    def stop_logcat_recording(self, silent: bool = False) -> None:
        if not self.logcat_recording:
            return
        self.logcat_record_stop_event.set()
        self._cancel_logcat_status_tick()
        with self.logcat_record_lock:
            process = self.logcat_record_process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
        if not silent:
            self.last_command_var.set("Stopping logcat and saving file…")
            self._append_output("Stopping logcat recording…\n")

    def _schedule_logcat_status_tick(self) -> None:
        self._cancel_logcat_status_tick()
        self._logcat_status_after_id = self.after(500, self._update_logcat_status_tick)

    def _cancel_logcat_status_tick(self) -> None:
        if self._logcat_status_after_id is not None:
            try:
                self.after_cancel(self._logcat_status_after_id)
            except tk.TclError:
                pass
            self._logcat_status_after_id = None

    def _update_logcat_status_tick(self) -> None:
        self._logcat_status_after_id = None
        if not self.logcat_recording or self._logcat_record_started_at is None:
            return
        elapsed = max(0, int(time.monotonic() - self._logcat_record_started_at))
        mins, secs = divmod(elapsed, 60)
        self.last_command_var.set(f"● Recording logcat ({mins:02d}:{secs:02d}) — click Stop to save")
        self._logcat_status_after_id = self.after(500, self._update_logcat_status_tick)

    def _logcat_record_worker(self, cmd: list[str], local_path: Path) -> None:
        message = ""
        line_count = 0
        try:
            local_path.parent.mkdir(parents=True, exist_ok=True)
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                **subprocess_no_window_options(),
            )
            with self.logcat_record_lock:
                self.logcat_record_process = process
            if self.logcat_record_stop_event.is_set() and process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass

            assert process.stdout is not None
            with local_path.open("w", encoding="utf-8", newline="\n") as log_file:
                while True:
                    line = process.stdout.readline()
                    if not line:
                        if process.poll() is not None or self.logcat_record_stop_event.is_set():
                            break
                        continue
                    log_file.write(line)
                    line_count += 1
                    if line_count % 100 == 0:
                        log_file.flush()
                    if self.logcat_record_stop_event.is_set():
                        break
                log_file.flush()

            if process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

            stderr_text = process.stderr.read().strip() if process.stderr is not None else ""
            if line_count > 0:
                message = f"Saved logcat ({line_count:,} lines) to: {local_path}"
            else:
                try:
                    local_path.unlink(missing_ok=True)
                except OSError:
                    pass
                if stderr_text:
                    message = f"Logcat failed: {stderr_text}"
                else:
                    message = "Logcat stopped: no log lines were captured."
        except FileNotFoundError:
            message = "adb not found. Set the full adb path or add adb to PATH."
        except OSError as error:
            message = f"Logcat failed: {error}"
        finally:
            with self.logcat_record_lock:
                self.logcat_record_process = None
            try:
                self.after(0, lambda text=message: self._finish_logcat_recording(text))
            except tk.TclError:
                pass

    def _finish_logcat_recording(self, message: str) -> None:
        self.logcat_recording = False
        self._logcat_record_started_at = None
        self._cancel_logcat_status_tick()
        try:
            self.logcat_record_button.configure(text="Log", style="Icon.TButton")
            self.last_command_var.set(message)
            self._append_output(message + "\n")
        except tk.TclError:
            pass

    def take_screenshot(self) -> None:
        output_dir = self._commit_output_dir_entry(show_log=False)
        adb_base = self._adb_base()
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"aaos_screenshot_{timestamp}.png"
        screenshot_path = output_dir / filename
        remote_path = f"/data/local/tmp/{filename}"

        self.last_command_var.set(f"screencap -> adb pull -> {screenshot_path}")
        self._append_output(
            "\n▶ Screenshot\n"
            f"$ {' '.join(adb_base + ['shell', 'screencap', '-p', remote_path])}\n"
            f"$ {' '.join(adb_base + ['pull', remote_path, str(screenshot_path)])}\n"
        )

        thread = threading.Thread(
            target=self._screenshot_worker,
            args=(adb_base, remote_path, screenshot_path),
            daemon=True,
        )
        thread.start()

    def _run_process_for_screenshot(self, cmd: list[str], timeout: int = 20) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **subprocess_no_window_options(),
        )

    @staticmethod
    def _is_valid_png(path: Path) -> bool:
        try:
            if not path.exists() or path.stat().st_size < 8:
                return False
            with path.open("rb") as file:
                return file.read(8) == b"\x89PNG\r\n\x1a\n"
        except OSError:
            return False

    def _screenshot_worker(self, adb: list[str], remote_path: str, screenshot_path: Path) -> None:
        try:
            screenshot_path.parent.mkdir(parents=True, exist_ok=True)

            # More reliable than streaming PNG bytes through stdout on Windows.
            # First write a real PNG file on the device, then pull that file to the save folder.
            capture = self._run_process_for_screenshot(adb + ["shell", "screencap", "-p", remote_path])
            if capture.returncode != 0:
                error = capture.stderr.strip() or capture.stdout.strip()
                message = error or f"Screenshot failed. Exit code: {capture.returncode}"
                self.after(0, lambda: self._append_output(message + "\n"))
                return

            pull = self._run_process_for_screenshot(adb + ["pull", remote_path, str(screenshot_path)])

            # Clean up the temporary screenshot on the Android device.
            self._run_process_for_screenshot(adb + ["shell", "rm", "-f", remote_path], timeout=8)

            if pull.returncode != 0:
                error = pull.stderr.strip() or pull.stdout.strip()
                try:
                    screenshot_path.unlink(missing_ok=True)
                except OSError:
                    pass
                message = error or f"adb pull failed. Exit code: {pull.returncode}"
            elif self._is_valid_png(screenshot_path):
                message = f"Saved screenshot to: {screenshot_path}"
            else:
                try:
                    screenshot_path.unlink(missing_ok=True)
                except OSError:
                    pass
                message = "Screenshot failed. The pulled file was not a valid PNG."
        except FileNotFoundError:
            message = "adb not found. Set the full adb path or add adb to PATH."
        except subprocess.TimeoutExpired:
            message = "Screenshot timeout. Check the emulator/device and authorization state."
        except OSError as error:
            message = f"Screenshot failed: {error}"

        self.after(0, lambda: self._append_output(message + "\n"))

    def _run_command_async(self, cmd: list[str], label: str, repeat: int, delay_ms: int, timeout: int = 12) -> None:
        self.last_command_var.set(" ".join(cmd))
        self._append_output(f"\n▶ {label}\n$ {' '.join(cmd)}\n")
        thread = threading.Thread(target=self._run_command_worker, args=(cmd, repeat, delay_ms, timeout), daemon=True)
        thread.start()

    def _run_command_worker(self, cmd: list[str], repeat: int, delay_ms: int, timeout: int) -> None:
        outputs: list[str] = []
        generation = self._command_generation()
        for index in range(repeat):
            if generation != self.command_stop_generation:
                outputs.append("Stopped by emergency stop.")
                break
            lines, failed, stopped = self._run_tracked_command(cmd, timeout, generation)
            outputs.extend(lines)
            if stopped:
                outputs.append("Stopped by emergency stop.")
                break
            if failed:
                break

            if index < repeat - 1 and delay_ms > 0:
                # Interruptible sleep so emergency stop can cut a repeat sequence short.
                deadline = time.monotonic() + delay_ms / 1000
                while time.monotonic() < deadline and generation == self.command_stop_generation:
                    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
                if generation != self.command_stop_generation:
                    outputs.append("Stopped by emergency stop.")
                    break

        if not outputs:
            outputs.append("OK")
        self.after(0, lambda: self._append_output("\n".join(outputs) + "\n"))

    def _command_generation(self) -> int:
        with self.command_processes_lock:
            return self.command_stop_generation

    def _run_tracked_command(self, cmd: list[str], timeout: float, generation: int) -> tuple[list[str], bool, bool]:
        """Run one subprocess in a way that emergency stop can terminate.

        Returns (output_lines, failed, stopped_by_emergency_stop).
        """
        try:
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                **subprocess_no_window_options(),
            )
        except FileNotFoundError:
            return ["adb not found. Set the full adb path or add adb to PATH."], True, False
        except OSError as error:
            return [f"Command failed: {error}"], True, False

        with self.command_processes_lock:
            if generation != self.command_stop_generation:
                try:
                    process.terminate()
                except OSError:
                    pass
                return [], True, True
            self.command_processes.add(process)
        try:
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                return ["Command timeout. Check the emulator/device and authorization state."], True, False
        finally:
            with self.command_processes_lock:
                self.command_processes.discard(process)

        outputs: list[str] = []
        if stdout and stdout.strip():
            outputs.append(stdout.strip())
        if stderr and stderr.strip():
            outputs.append(stderr.strip())
        if generation != self.command_stop_generation:
            return outputs, True, True
        if process.returncode != 0:
            outputs.append(f"Exit code: {process.returncode}")
            return outputs, True, False
        return outputs, False, False

    def _append_output(self, text: str) -> None:
        self.output.insert("end", text)
        self.output.see("end")

    def _append_output_threadsafe(self, text: str) -> None:
        if threading.current_thread() is threading.main_thread():
            self._append_output(text)
            return
        try:
            self.after(0, lambda t=text: self._append_output(t))
        except tk.TclError:
            pass

    def _set_status_threadsafe(self, text: str) -> None:
        if threading.current_thread() is threading.main_thread():
            self.last_command_var.set(text)
            return
        try:
            self.after(0, lambda t=text: self.last_command_var.set(t))
        except tk.TclError:
            pass


def main() -> None:
    hide_console_window()
    app = RotaryControlPanel()
    app.mainloop()


if __name__ == "__main__":
    main()

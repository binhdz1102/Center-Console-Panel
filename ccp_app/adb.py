"""Subprocess helpers, Windows console handling, and ADB media command builders."""

from __future__ import annotations

import ctypes
import struct
import subprocess
import sys
from pathlib import Path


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


def subprocess_text_options() -> dict[str, object]:
    """Return unified UTF-8 text-decoding and no-window options for ADB subprocesses."""
    options = subprocess_no_window_options()
    options["text"] = True
    options["encoding"] = "utf-8"
    options["errors"] = "replace"
    return options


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


def is_valid_png(path: Path) -> bool:
    """Return True if path exists and starts with the PNG magic signature."""
    try:
        if not path.exists() or path.stat().st_size < 8:
            return False
        with path.open("rb") as file:
            return file.read(8) == b"\x89PNG\r\n\x1a\n"
    except OSError:
        return False


def png_dimensions(path: Path) -> tuple[int, int] | None:
    """Read (width, height) from a PNG IHDR chunk without external image libraries."""
    try:
        with path.open("rb") as file:
            header = file.read(24)
        if len(header) != 24 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
            return None
        return struct.unpack(">II", header[16:24])
    except (OSError, struct.error):
        return None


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

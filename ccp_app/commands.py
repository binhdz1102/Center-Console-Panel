"""Command tokenization, safety classification, macro parsing, and ADB device selection."""

from __future__ import annotations

import re
import shlex

from ccp_app.constants import (
    GLOBAL_ADB_SUBCOMMANDS,
    HIGH_RISK_PAIRS,
    HIGH_RISK_TOKENS,
    MEDIUM_RISK_PAIRS,
    MEDIUM_RISK_TOKENS,
)

_SHELL_SEPARATOR_RE = re.compile(r"\s*(?:&&|\|\||[;|\n])\s*")
_BIN_DIR_NAMES = frozenset({"bin", "sbin", "xbin", "system", "vendor"})


def tokenize_command_line(command_line: str) -> list[str]:
    """Split a command line into argv tokens while preserving Windows backslashes.

    Uses non-POSIX shlex parsing so unquoted Windows paths such as
    ``C:\\Users\\me\\app.apk`` keep their backslashes intact, while outer
    single or double quotes are unwrapped cleanly.
    """
    try:
        raw_tokens = shlex.split(command_line, comments=False, posix=False)
    except ValueError as error:
        raise ValueError(f"Invalid command syntax: {error}") from error

    tokens: list[str] = []
    for token in raw_tokens:
        if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
            tokens.append(token[1:-1])
        else:
            tokens.append(token)
    return tokens


def looks_like_adb_executable(token: str) -> bool:
    normalized = token.strip('"').replace("\\", "/")
    name = normalized.rsplit("/", 1)[-1].lower()
    return name in {"adb", "adb.exe"}


def _has_explicit_adb_target(args: list[str]) -> bool:
    """Return True if ADB arguments already select a target (-s, -d, -e, -t)."""
    index = 0
    while index < len(args):
        token = args[index]
        if token in {"-s", "-t", "-H", "-P"}:
            if token in {"-s", "-t"}:
                return True
            index += 2
            continue
        if token in {"-d", "-e"}:
            return True
        if token.startswith("-"):
            index += 1
            continue
        break
    return False


def _first_adb_subcommand(args: list[str]) -> str | None:
    """Return the first non-option ADB subcommand name, skipping global flags."""
    index = 0
    while index < len(args):
        token = args[index]
        if token in {"-s", "-t", "-H", "-P", "-L"}:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token.lower()
    return None


def build_custom_command(command_line: str, adb_path: str = "adb", serial: str = "") -> list[str]:
    """Build an argv list from a user command line, substituting ADB path and `-s <serial>`."""
    tokens = tokenize_command_line(command_line)
    if not tokens:
        raise ValueError("No command selected.")

    if looks_like_adb_executable(tokens[0]):
        adb = adb_path.strip() or tokens[0]
        rest = tokens[1:]
        subcommand = _first_adb_subcommand(rest)
        if subcommand in GLOBAL_ADB_SUBCOMMANDS or _has_explicit_adb_target(rest):
            return [adb] + rest
        base = [adb]
        clean_serial = serial.strip()
        if clean_serial:
            base.extend(["-s", clean_serial])
        return base + rest

    return tokens


def _normalize_command_token(token: str, at_command_position: bool) -> str:
    lowered = token.strip().strip("'\"").lower()
    if not lowered:
        return ""
    normalized_path = lowered.replace("\\", "/")
    if "/" not in normalized_path:
        if normalized_path.endswith(".exe"):
            return normalized_path[:-4]
        return normalized_path

    parts = [part for part in normalized_path.split("/") if part]
    if not parts:
        return lowered
    basename = parts[-1]
    if basename.endswith(".exe"):
        basename = basename[:-4]
    parent = parts[-2] if len(parts) >= 2 else ""
    if at_command_position or parent in _BIN_DIR_NAMES or normalized_path.endswith(".exe"):
        return basename
    return lowered


def _expand_shell_segments(tokens: list[str]) -> list[list[str]]:
    """Expand nested shell command strings and split on shell separators into command segments."""
    segments: list[list[str]] = []
    current: list[str] = []

    def flush() -> None:
        nonlocal current
        if current:
            segments.append(current)
            current = []

    for token in tokens:
        # Handle quoted compound commands such as: adb shell "rm -rf /sdcard/*"
        if any(sep in token for sep in (" ", "\t", ";", "|", "&", "\n")):
            for chunk in _SHELL_SEPARATOR_RE.split(token):
                chunk = chunk.strip()
                if not chunk:
                    flush()
                    continue
                try:
                    inner = tokenize_command_line(chunk)
                except ValueError:
                    inner = chunk.split()
                if current and len(inner) > 0:
                    # e.g. `adb shell "rm -rf /"` -> start a new segment for the shell payload
                    flush()
                for part in inner:
                    if part in {";", "&&", "||", "|"}:
                        flush()
                    else:
                        current.append(part)
                flush()
        elif token in {";", "&&", "||", "|"}:
            flush()
        else:
            current.append(token)
    flush()
    return segments


def _strip_adb_fastboot_target_flags(segment: list[str]) -> list[str]:
    """Strip `-s <serial>` / `-t <id>` / `-H <host>` / `-P <port>` flags after adb/fastboot."""
    if not segment:
        return segment
    head = _normalize_command_token(segment[0], at_command_position=True)
    if head not in {"adb", "fastboot"}:
        return segment
    cleaned = [head]
    index = 1
    while index < len(segment):
        tok = segment[index]
        if tok in {"-s", "-t", "-H", "-P", "-L"}:
            index += 2
            continue
        if tok in {"-d", "-e"}:
            index += 1
            continue
        cleaned.extend(segment[index:])
        break
    return cleaned


def assess_command_risk(tokens: list[str]) -> tuple[str, list[str]]:
    """Classify a built command as "high", "medium" or "none" risk.

    Handles both tokenized commands and quoted inner shell payloads (such as
    ``adb shell "rm -rf /sdcard/*"`` or ``/system/bin/rm``), while ignoring
    harmless substrings inside unrelated words (e.g. ``permissions``).
    """
    segments = _expand_shell_segments(tokens)
    high_matched: list[str] = []
    medium_matched: list[str] = []

    for raw_segment in segments:
        stripped = _strip_adb_fastboot_target_flags(raw_segment)
        normalized: list[str] = []
        cmd_pos = True
        for token in stripped:
            norm = _normalize_command_token(token, at_command_position=cmd_pos)
            normalized.append(norm)
            # Tokens right after shell/sh/-c/su/busybox/exec start a new command position.
            cmd_pos = norm in {"shell", "sh", "ash", "bash", "-c", "su", "busybox", "exec"}

        high_matched.extend(tok for tok in normalized if tok in HIGH_RISK_TOKENS)
        high_matched.extend(
            f"{a} {b}" for a, b in zip(normalized, normalized[1:]) if (a, b) in HIGH_RISK_PAIRS
        )
        # Also detect `fastboot ... -w` even when flags sit between `fastboot` and `-w`.
        if normalized and normalized[0] == "fastboot" and "-w" in normalized[1:]:
            if "fastboot -w" not in high_matched:
                high_matched.append("fastboot -w")

        medium_matched.extend(tok for tok in normalized if tok in MEDIUM_RISK_TOKENS)
        medium_matched.extend(
            f"{a} {b}" for a, b in zip(normalized, normalized[1:]) if (a, b) in MEDIUM_RISK_PAIRS
        )

    if high_matched:
        return "high", high_matched
    if medium_matched:
        return "medium", medium_matched
    return "none", []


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


def parse_macro_wait(step: str) -> int | None:
    """Return the milliseconds of a 'wait <ms>' macro step, or None."""
    parts = step.split()
    if not parts or parts[0].lower() != "wait":
        return None
    if len(parts) != 2 or not parts[1].isdigit():
        raise ValueError(f"Invalid wait step '{step}'. Use 'wait <milliseconds>'.")
    return int(parts[1])


def parse_adb_devices(output: str) -> list[tuple[str, str]]:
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

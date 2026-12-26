"""Physical hardware button press/hold/release controller for AAOS."""

from __future__ import annotations

import queue
import threading
import time

from ccp_app.constants import ACTION_NAMES, KEY_CODES, LONG_PRESS_THRESHOLD_MS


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
        or ("not found" in combined and "car_service" in combined)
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

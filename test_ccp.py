import tempfile
import threading
import time
import unittest
from pathlib import Path

from ccp import (
    AppSettingsStore,
    GestureProfileStore,
    KEY_CODES,
    PhysicalKeyController,
    RotaryControlPanel,
    TouchEventRecorder,
    assess_command_risk,
    build_custom_command,
    build_key_event_command,
    build_key_fallback_command,
    build_logcat_command,
    build_screenrecord_start_command,
    build_screenrecord_stop_command,
    detect_inject_key_fallback,
    is_valid_mp4,
    resolve_output_dir,
    select_preferred_serial,
    subprocess_text_options,
    tokenize_command_line,
)


class GestureProfileStoreTests(unittest.TestCase):
    def test_round_trip_profile(self) -> None:
        profile = {
            "name": "Morning route",
            "screen_width": 1920,
            "screen_height": 720,
            "gestures": [
                {"type": "tap", "offset_ms": 125, "duration_ms": 70, "x": 500, "y": 300},
                {
                    "type": "swipe",
                    "offset_ms": 750,
                    "duration_ms": 420,
                    "x1": 800,
                    "y1": 500,
                    "x2": 300,
                    "y2": 500,
                },
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profiles.json"
            store = GestureProfileStore(path)
            clean = store.validate_profile(profile)
            store.profiles["Morning route"] = clean
            store.save()

            restored = GestureProfileStore(path)
            self.assertEqual(restored.load(), [])
            self.assertEqual(restored.profiles["Morning route"]["gestures"], clean["gestures"])

    def test_rejects_coordinate_outside_screen(self) -> None:
        profile = {
            "name": "Unsafe",
            "screen_width": 100,
            "screen_height": 50,
            "gestures": [
                {"type": "tap", "offset_ms": 0, "duration_ms": 50, "x": 100, "y": 10},
            ],
        }
        with self.assertRaises(ValueError):
            GestureProfileStore.validate_profile(profile)


class GestureCommandTests(unittest.TestCase):
    def test_swipe_command_uses_recorded_duration(self) -> None:
        command = RotaryControlPanel._gesture_adb_command(
            ["adb", "-s", "device"],
            {
                "type": "swipe",
                "offset_ms": 100,
                "duration_ms": 375,
                "x1": 10,
                "y1": 20,
                "x2": 30,
                "y2": 40,
            },
        )
        self.assertEqual(
            command,
            ["adb", "-s", "device", "shell", "input", "touchscreen", "swipe", "10", "20", "30", "40", "375"],
        )

    def test_zoom_command_starts_two_swipes_directly_in_adb_shell(self) -> None:
        command = RotaryControlPanel._gesture_adb_command(
            ["adb"],
            {
                "type": "zoom_in",
                "offset_ms": 0,
                "duration_ms": 500,
                "p1x1": 45,
                "p1y1": 50,
                "p1x2": 20,
                "p1y2": 50,
                "p2x1": 55,
                "p2y1": 50,
                "p2x2": 80,
                "p2y2": 50,
            },
        )
        # Must pass the script directly to `adb shell` (no nested `sh -c`).
        self.assertEqual(command[:2], ["adb", "shell"])
        self.assertEqual(len(command), 3)
        self.assertIn(" & ", command[-1])
        self.assertTrue(command[-1].endswith("& wait"))

    def test_double_tap_command_passes_script_directly_to_adb_shell(self) -> None:
        command = RotaryControlPanel._gesture_adb_command(
            ["adb", "-s", "car1"],
            {"type": "double_tap", "offset_ms": 0, "duration_ms": 50, "gap_ms": 180, "x": 120, "y": 240},
        )
        self.assertEqual(command[:4], ["adb", "-s", "car1", "shell"])
        self.assertEqual(len(command), 5)
        self.assertIn("sleep 0.180", command[4])
        self.assertEqual(command[4].count("input touchscreen tap 120 240"), 2)


class TouchEventRecorderTests(unittest.TestCase):
    CAPABILITIES = """add device 1: /dev/input/event2
  name:     \"gpio-keys\"
add device 2: /dev/input/event5
  name:     \"AAOS touchscreen\"
  events:
    KEY (0001): BTN_TOUCH
    ABS (0003):
      ABS_MT_POSITION_X  : value 0, min 0, max 1000, fuzz 0
      ABS_MT_POSITION_Y  : value 0, min 0, max 500, fuzz 0
"""

    def test_finds_multitouch_device_and_ranges(self) -> None:
        path, x_range, y_range = RotaryControlPanel._parse_touch_device(self.CAPABILITIES)
        self.assertEqual(path, "/dev/input/event5")
        self.assertEqual(x_range, (0, 1000))
        self.assertEqual(y_range, (0, 500))

    @staticmethod
    def _touch(recorder: TouchEventRecorder, started: float, x: int, y: int, ended: float) -> None:
        recorder.feed("[ 1.0] EV_ABS ABS_MT_TRACKING_ID 00000001", started)
        recorder.feed(f"[ 1.0] EV_ABS ABS_MT_POSITION_X {x:08x}", started)
        recorder.feed(f"[ 1.0] EV_ABS ABS_MT_POSITION_Y {y:08x}", started)
        recorder.feed("[ 1.0] EV_SYN SYN_REPORT 00000000", started)
        recorder.feed("[ 1.1] EV_ABS ABS_MT_TRACKING_ID ffffffff", ended)
        recorder.feed("[ 1.1] EV_SYN SYN_REPORT 00000000", ended)

    def test_two_nearby_taps_become_double_tap(self) -> None:
        recorder = TouchEventRecorder((1001, 501), (0, 1000), (0, 500), 0, 10.0)
        self._touch(recorder, 10.1, 200, 100, 10.18)
        self._touch(recorder, 10.35, 205, 102, 10.43)
        gestures = recorder.finish(10.5)
        self.assertEqual(len(gestures), 1)
        self.assertEqual(gestures[0]["type"], "double_tap")
        self.assertEqual(gestures[0]["gap_ms"], 250)

    def test_drag_becomes_swipe_with_recorded_timing(self) -> None:
        recorder = TouchEventRecorder((1001, 501), (0, 1000), (0, 500), 0, 20.0)
        recorder.feed("[ 2.0] EV_ABS ABS_MT_TRACKING_ID 00000001", 20.2)
        recorder.feed("[ 2.0] EV_ABS ABS_MT_POSITION_X 00000064", 20.2)
        recorder.feed("[ 2.0] EV_ABS ABS_MT_POSITION_Y 00000064", 20.2)
        recorder.feed("[ 2.0] EV_SYN SYN_REPORT 00000000", 20.2)
        recorder.feed("[ 2.3] EV_ABS ABS_MT_POSITION_X 00000384", 20.5)
        recorder.feed("[ 2.3] EV_SYN SYN_REPORT 00000000", 20.5)
        recorder.feed("[ 2.4] EV_ABS ABS_MT_TRACKING_ID ffffffff", 20.6)
        recorder.feed("[ 2.4] EV_SYN SYN_REPORT 00000000", 20.6)
        gesture = recorder.finish()[0]
        self.assertEqual(gesture["type"], "swipe")
        self.assertEqual(gesture["offset_ms"], 200)
        self.assertEqual(gesture["duration_ms"], 400)
        self.assertEqual((gesture["x1"], gesture["x2"]), (100, 900))

    def test_uses_kernel_timestamps_even_when_host_pipe_bursts(self) -> None:
        recorder = TouchEventRecorder((1001, 501), (0, 1000), (0, 500), 0, 50.0)
        # All lines arrive at the exact same host time (50.6), simulating USB pipe buffering.
        # Kernel timestamps still record an accurate 350ms swipe.
        recorder.feed("[  100.250000] EV_ABS ABS_MT_TRACKING_ID 00000001", 50.6)
        recorder.feed("[  100.250000] EV_ABS ABS_MT_POSITION_X 00000064", 50.6)
        recorder.feed("[  100.250000] EV_ABS ABS_MT_POSITION_Y 00000064", 50.6)
        recorder.feed("[  100.250000] EV_SYN SYN_REPORT 00000000", 50.6)
        recorder.feed("[  100.500000] EV_ABS ABS_MT_POSITION_X 00000384", 50.6)
        recorder.feed("[  100.500000] EV_SYN SYN_REPORT 00000000", 50.6)
        recorder.feed("[  100.600000] EV_ABS ABS_MT_TRACKING_ID ffffffff", 50.6)
        recorder.feed("[  100.600000] EV_SYN SYN_REPORT 00000000", 50.6)
        gesture = recorder.finish()[0]
        self.assertEqual(gesture["type"], "swipe")
        self.assertEqual(gesture["duration_ms"], 350)

    def test_btn_touch_up_clears_stale_coordinates(self) -> None:
        recorder = TouchEventRecorder((1001, 501), (0, 1000), (0, 500), 0, 0.0)
        recorder.feed("[ 1.0] EV_KEY BTN_TOUCH DOWN", 1.0)
        recorder.feed("[ 1.0] EV_ABS ABS_X 00000064", 1.0)
        recorder.feed("[ 1.0] EV_ABS ABS_Y 00000064", 1.0)
        recorder.feed("[ 1.0] EV_SYN SYN_REPORT 00000000", 1.0)
        recorder.feed("[ 1.1] EV_KEY BTN_TOUCH UP", 1.1)
        recorder.feed("[ 1.1] EV_SYN SYN_REPORT 00000000", 1.1)
        # Next touch starts with BTN_TOUCH DOWN before new coordinates arrive.
        recorder.feed("[ 2.0] EV_KEY BTN_TOUCH DOWN", 2.0)
        recorder.feed("[ 2.0] EV_SYN SYN_REPORT 00000000", 2.0)
        recorder.feed("[ 2.05] EV_ABS ABS_X 000002bc", 2.05)
        recorder.feed("[ 2.05] EV_ABS ABS_Y 0000012c", 2.05)
        recorder.feed("[ 2.05] EV_SYN SYN_REPORT 00000000", 2.05)
        recorder.feed("[ 2.1] EV_KEY BTN_TOUCH UP", 2.1)
        recorder.feed("[ 2.1] EV_SYN SYN_REPORT 00000000", 2.1)
        gestures = recorder.finish()
        self.assertEqual(len(gestures), 2)
        self.assertEqual(gestures[1]["type"], "tap")
        self.assertEqual((gestures[1]["x"], gestures[1]["y"]), (700, 300))


class CommandRiskTests(unittest.TestCase):
    def test_rm_is_high_risk(self) -> None:
        level, patterns = assess_command_risk(["adb", "-s", "x", "shell", "rm", "-f", "/sdcard/a"])
        self.assertEqual(level, "high")
        self.assertIn("rm", patterns)

    def test_pm_clear_is_high_risk(self) -> None:
        level, patterns = assess_command_risk(["adb", "shell", "pm", "clear", "com.example"])
        self.assertEqual(level, "high")
        self.assertIn("pm clear", patterns)

    def test_reboot_and_wipe_are_high_risk(self) -> None:
        self.assertEqual(assess_command_risk(["adb", "-s", "x", "reboot"])[0], "high")
        self.assertEqual(assess_command_risk(["adb", "reboot", "bootloader"])[0], "high")
        self.assertEqual(assess_command_risk(["fastboot", "-w"])[0], "high")

    def test_disconnect_and_force_stop_are_medium_risk(self) -> None:
        level, patterns = assess_command_risk(["adb", "disconnect"])
        self.assertEqual(level, "medium")
        self.assertIn("disconnect", patterns)
        self.assertEqual(assess_command_risk(["adb", "shell", "am", "force-stop", "com.example"])[0], "medium")

    def test_read_only_commands_are_safe(self) -> None:
        self.assertEqual(assess_command_risk(["adb", "devices"])[0], "none")
        self.assertEqual(assess_command_risk(["adb", "shell", "dumpsys", "window"])[0], "none")
        self.assertEqual(assess_command_risk(["adb", "shell", "input", "keyevent", "3"])[0], "none")

    def test_risky_substring_inside_harmless_token_is_ignored(self) -> None:
        # "permissions" contains "rm" but must not be flagged.
        self.assertEqual(assess_command_risk(["adb", "shell", "dumpsys", "package", "permissions"])[0], "none")

    def test_quoted_shell_and_path_prefixed_commands_are_caught(self) -> None:
        level, patterns = assess_command_risk(["adb", "shell", "rm -rf /sdcard/*"])
        self.assertEqual(level, "high")
        self.assertIn("rm", patterns)

        level, patterns = assess_command_risk(["adb", "shell", "sh", "-c", "echo hi; /system/bin/rm -rf /data"])
        self.assertEqual(level, "high")
        self.assertIn("rm", patterns)

        self.assertEqual(assess_command_risk(["adb", "shell", "/sbin/reboot"])[0], "high")

    def test_adb_uninstall_and_fastboot_wipe_vs_harmless_dash_w(self) -> None:
        self.assertEqual(assess_command_risk(["adb", "uninstall", "com.example"])[0], "high")
        self.assertEqual(assess_command_risk(["adb", "-s", "emu", "uninstall", "com.example"])[0], "high")
        self.assertEqual(assess_command_risk(["fastboot", "-s", "abc", "-w"])[0], "high")
        # Standalone `-w` on non-fastboot commands must not produce a false positive.
        self.assertEqual(assess_command_risk(["adb", "shell", "grep", "-w", "foo", "/proc/meminfo"])[0], "none")


class CustomCommandBuilderTests(unittest.TestCase):
    def test_preserves_windows_backslashes_and_unwraps_quotes(self) -> None:
        self.assertEqual(
            tokenize_command_line(r"adb push C:\Users\me\app.apk /sdcard/"),
            ["adb", "push", r"C:\Users\me\app.apk", "/sdcard/"],
        )
        self.assertEqual(
            tokenize_command_line(r'adb push "C:\My Folder\app.apk" /sdcard/'),
            ["adb", "push", r"C:\My Folder\app.apk", "/sdcard/"],
        )

    def test_respects_global_subcommands_and_existing_serial_flag(self) -> None:
        # Global ADB commands must not get `-s <serial>`.
        self.assertEqual(
            build_custom_command("adb disconnect", adb_path="adb", serial="car1"),
            ["adb", "disconnect"],
        )
        self.assertEqual(
            build_custom_command("adb connect 192.168.1.5:5555", adb_path="adb", serial="car1"),
            ["adb", "connect", "192.168.1.5:5555"],
        )
        self.assertEqual(
            build_custom_command("adb kill-server", adb_path="adb", serial="car1"),
            ["adb", "kill-server"],
        )
        # Explicit `-s` must not be duplicated.
        self.assertEqual(
            build_custom_command("adb -s other shell date", adb_path="adb", serial="car1"),
            ["adb", "-s", "other", "shell", "date"],
        )
        # Regular command gets `-s <serial>` and custom adb path.
        self.assertEqual(
            build_custom_command("adb shell date", adb_path=r"C:\sdk\adb.exe", serial="car1"),
            [r"C:\sdk\adb.exe", "-s", "car1", "shell", "date"],
        )

    def test_subprocess_text_options_enforce_utf8_replace(self) -> None:
        opts = subprocess_text_options()
        self.assertTrue(opts["text"])
        self.assertEqual(opts["encoding"], "utf-8")
        self.assertEqual(opts["errors"], "replace")


class AdbDevicesParserTests(unittest.TestCase):
    def test_parses_serials_and_states(self) -> None:
        output = (
            "List of devices attached\n"
            "emulator-5554\tdevice\n"
            "ABC123\tunauthorized\n"
            "DROID1\toffline product:r\n"
            "* daemon not running; starting now at tcp:5037\n"
            "* daemon started successfully\n"
        )
        self.assertEqual(
            RotaryControlPanel._parse_adb_devices(output),
            [("emulator-5554", "device"), ("ABC123", "unauthorized"), ("DROID1", "offline")],
        )

    def test_empty_output_gives_no_devices(self) -> None:
        self.assertEqual(RotaryControlPanel._parse_adb_devices("List of devices attached\n\n"), [])
        self.assertEqual(RotaryControlPanel._parse_adb_devices(""), [])

    def test_select_preferred_serial_auto_connect_rules(self) -> None:
        # Single ready device is always selected even if another is unauthorized.
        devices = [("ABC123", "unauthorized"), ("emulator-5554", "device")]
        self.assertEqual(select_preferred_serial(devices, ""), "emulator-5554")

        # Current ready serial is preserved when multiple devices are connected.
        multi = [("dev-1", "device"), ("dev-2", "device")]
        self.assertEqual(select_preferred_serial(multi, "dev-2", last_serial="dev-1"), "dev-2")

        # Remembered last_serial is preferred on startup when multiple devices are connected.
        self.assertEqual(select_preferred_serial(multi, "", last_serial="dev-2"), "dev-2")

        # Falls back to the first ready device when neither current nor last_serial matches.
        self.assertEqual(select_preferred_serial(multi, "stale-serial", last_serial="gone"), "dev-1")

        # Returns None when no device is ready.
        self.assertIsNone(select_preferred_serial([("ABC123", "unauthorized")], ""))


class GestureDurationOverrideTests(unittest.TestCase):
    def test_duration_override_replaces_recorded_duration(self) -> None:
        command = RotaryControlPanel._gesture_adb_command(
            ["adb"],
            {"type": "swipe", "offset_ms": 0, "duration_ms": 375, "x1": 1, "y1": 2, "x2": 3, "y2": 4},
            duration_override=1500,
        )
        self.assertEqual(command[-1], "1500")

    def test_no_override_uses_recorded_duration(self) -> None:
        command = RotaryControlPanel._gesture_adb_command(
            ["adb"],
            {"type": "swipe", "offset_ms": 0, "duration_ms": 375, "x1": 1, "y1": 2, "x2": 3, "y2": 4},
        )
        self.assertEqual(command[-1], "375")


class MacroParsingTests(unittest.TestCase):
    def test_parse_full_macro_line(self) -> None:
        name, steps = RotaryControlPanel.parse_macro_line(
            "  Home then back ::  adb shell input keyevent 3 ;; wait 500;;adb shell input keyevent 4 "
        )
        self.assertEqual(name, "Home then back")
        self.assertEqual(steps, ["adb shell input keyevent 3", "wait 500", "adb shell input keyevent 4"])

    def test_comments_and_blank_lines_are_skipped(self) -> None:
        self.assertIsNone(RotaryControlPanel.parse_macro_line("# comment"))
        self.assertIsNone(RotaryControlPanel.parse_macro_line("   "))
        self.assertIsNone(RotaryControlPanel.parse_macro_line(""))

    def test_missing_separator_or_steps_is_an_error(self) -> None:
        with self.assertRaises(ValueError):
            RotaryControlPanel.parse_macro_line("Just a command without separator")
        with self.assertRaises(ValueError):
            RotaryControlPanel.parse_macro_line("Empty ::")
        with self.assertRaises(ValueError):
            RotaryControlPanel.parse_macro_line(":: adb devices")

    def test_parse_wait_steps(self) -> None:
        self.assertEqual(RotaryControlPanel.parse_macro_wait("wait 500"), 500)
        self.assertEqual(RotaryControlPanel.parse_macro_wait("WAIT 0"), 0)
        self.assertIsNone(RotaryControlPanel.parse_macro_wait("adb devices"))
        with self.assertRaises(ValueError):
            RotaryControlPanel.parse_macro_wait("wait")
        with self.assertRaises(ValueError):
            RotaryControlPanel.parse_macro_wait("wait 500 extra")
        with self.assertRaises(ValueError):
            RotaryControlPanel.parse_macro_wait("wait abc")


class PhysicalKeyGestureTests(unittest.TestCase):
    def test_build_key_event_command_places_action_before_keycode(self) -> None:
        self.assertEqual(
            build_key_event_command(["adb", "-s", "emu"], "enter", action="down"),
            ["adb", "-s", "emu", "shell", "cmd", "car_service", "inject-key", "-a", "down", "23"],
        )
        self.assertEqual(
            build_key_event_command(["adb", "-s", "emu"], "back", action="up"),
            ["adb", "-s", "emu", "shell", "cmd", "car_service", "inject-key", "-a", "up", "4"],
        )
        self.assertEqual(
            build_key_event_command(["adb"], "home", down_delay_ms=750),
            ["adb", "shell", "cmd", "car_service", "inject-key", "-t", "750", "3"],
        )
        for key, code in KEY_CODES.items():
            cmd = build_key_event_command(["adb"], key)
            self.assertEqual(cmd[-1], str(code))

    def test_build_key_event_command_rejects_invalid_key_or_action(self) -> None:
        with self.assertRaises(ValueError):
            build_key_event_command(["adb"], "rotate_left", action="down")
        with self.assertRaises(ValueError):
            build_key_event_command(["adb"], "enter", action="hold")

    def test_build_key_fallback_command_short_and_long_press(self) -> None:
        self.assertEqual(
            build_key_fallback_command(["adb"], "back", long_press=False),
            ["adb", "shell", "input", "keyevent", "4"],
        )
        self.assertEqual(
            build_key_fallback_command(["adb"], "enter", long_press=True),
            ["adb", "shell", "input", "keyevent", "--longpress", "23"],
        )

    def test_detect_inject_key_fallback(self) -> None:
        self.assertEqual(
            detect_inject_key_fallback(["cmd: Can't find service: car_service"]),
            "input_keyevent",
        )
        self.assertEqual(
            detect_inject_key_fallback(["Error: Unknown option -a"]),
            "inject_key_timed",
        )
        self.assertIsNone(detect_inject_key_fallback(["adb: device offline"]))

    def test_press_hold_release_dispatches_down_then_up_in_order(self) -> None:
        executed: list[list[str]] = []
        logs: list[str] = []
        statuses: list[str] = []

        def fake_executor(cmd: list[str], timeout: float, generation: int):
            executed.append(cmd)
            return [], False, False

        controller = PhysicalKeyController(
            executor=fake_executor,
            get_generation=lambda: 0,
            on_log=logs.append,
            on_status=statuses.append,
            start_worker=False,
        )

        self.assertTrue(controller.press("enter", ["adb", "-s", "car1"], now=10.0))
        # Duplicate press while still held (e.g., key auto-repeat) is ignored.
        self.assertFalse(controller.press("enter", ["adb", "-s", "car1"], now=10.2))
        self.assertEqual(controller.pressed_keys, ("enter",))

        held_ms = controller.release("enter", now=10.85)
        self.assertEqual(held_ms, 850)
        self.assertEqual(controller.pressed_keys, ())

        while not controller._queue.empty():
            controller.process_item(controller._queue.get_nowait())

        self.assertEqual(
            executed,
            [
                ["adb", "-s", "car1", "shell", "cmd", "car_service", "inject-key", "-a", "down", "23"],
                ["adb", "-s", "car1", "shell", "cmd", "car_service", "inject-key", "-a", "up", "23"],
            ],
        )
        self.assertTrue(any("held 850 ms" in line for line in logs))

    def test_worker_serializes_rapid_press_and_release(self) -> None:
        executed: list[str] = []
        done = threading.Event()

        def slow_down_executor(cmd: list[str], timeout: float, generation: int):
            action = cmd[cmd.index("-a") + 1]
            if action == "down":
                time.sleep(0.03)
            executed.append(f"{action}:{cmd[-1]}")
            if len(executed) == 4:
                done.set()
            return [], False, False

        controller = PhysicalKeyController(
            executor=slow_down_executor,
            get_generation=lambda: 0,
            on_log=lambda _: None,
            on_status=lambda _: None,
            start_worker=True,
        )
        try:
            controller.press("back", ["adb"], now=1.0)
            controller.release("back", now=1.05)
            controller.press("enter", ["adb"], now=1.1)
            controller.release("enter", now=1.2)
            self.assertTrue(done.wait(timeout=2.0))
            self.assertEqual(executed, ["down:4", "up:4", "down:23", "up:23"])
        finally:
            controller.close()

    def test_fallback_to_input_keyevent_when_car_service_missing(self) -> None:
        executed: list[list[str]] = []

        def missing_car_service_executor(cmd: list[str], timeout: float, generation: int):
            executed.append(cmd)
            if "car_service" in cmd:
                return ["cmd: Can't find service: car_service"], True, False
            return [], False, False

        controller = PhysicalKeyController(
            executor=missing_car_service_executor,
            get_generation=lambda: 0,
            on_log=lambda _: None,
            on_status=lambda _: None,
            start_worker=False,
        )

        # Short press (< 500ms) falls back to regular input keyevent.
        controller.press("back", ["adb"], now=1.0)
        controller.release("back", now=1.15)
        # Long press (>= 500ms) falls back to input keyevent --longpress.
        controller.press("home", ["adb"], now=2.0)
        controller.release("home", now=2.8)

        while not controller._queue.empty():
            controller.process_item(controller._queue.get_nowait())

        self.assertEqual(
            executed,
            [
                ["adb", "shell", "cmd", "car_service", "inject-key", "-a", "down", "4"],
                ["adb", "shell", "input", "keyevent", "4"],
                ["adb", "shell", "cmd", "car_service", "inject-key", "-a", "down", "3"],
                ["adb", "shell", "input", "keyevent", "--longpress", "3"],
            ],
        )

    def test_fallback_to_timed_inject_key_when_action_flag_unsupported(self) -> None:
        executed: list[list[str]] = []

        def no_action_flag_executor(cmd: list[str], timeout: float, generation: int):
            executed.append(cmd)
            if "-a" in cmd:
                return ["Unknown option: -a"], True, False
            return [], False, False

        controller = PhysicalKeyController(
            executor=no_action_flag_executor,
            get_generation=lambda: 0,
            on_log=lambda _: None,
            on_status=lambda _: None,
            start_worker=False,
        )

        controller.press("tilt_up", ["adb"], now=5.0)
        controller.release("tilt_up", now=5.62)

        while not controller._queue.empty():
            controller.process_item(controller._queue.get_nowait())

        self.assertEqual(
            executed,
            [
                ["adb", "shell", "cmd", "car_service", "inject-key", "-a", "down", "280"],
                ["adb", "shell", "cmd", "car_service", "inject-key", "-t", "620", "280"],
            ],
        )

    def test_release_all_prevents_stuck_keys_after_emergency_stop(self) -> None:
        executed: list[list[str]] = []
        generation = [0]

        def fake_executor(cmd: list[str], timeout: float, gen: int):
            executed.append(cmd)
            return [], False, False

        controller = PhysicalKeyController(
            executor=fake_executor,
            get_generation=lambda: generation[0],
            on_log=lambda _: None,
            on_status=lambda _: None,
            start_worker=False,
        )

        controller.press("enter", ["adb"], now=1.0)
        # Process the DOWN event so the key is now held on the device.
        controller.process_item(controller._queue.get_nowait())

        # Emergency stop bumps generation, then releases all held keys.
        generation[0] += 1
        released = controller.release_all(now=2.0, reason="emergency stop")
        self.assertEqual(released, ["enter"])
        self.assertEqual(controller.pressed_keys, ())

        controller.process_item(controller._queue.get_nowait())
        self.assertEqual(
            executed,
            [
                ["adb", "shell", "cmd", "car_service", "inject-key", "-a", "down", "23"],
                ["adb", "shell", "cmd", "car_service", "inject-key", "-a", "up", "23"],
            ],
        )

    def test_stale_unstarted_down_skips_matching_up(self) -> None:
        executed: list[list[str]] = []
        generation = [0]

        def fake_executor(cmd: list[str], timeout: float, gen: int):
            executed.append(cmd)
            return [], False, False

        controller = PhysicalKeyController(
            executor=fake_executor,
            get_generation=lambda: generation[0],
            on_log=lambda _: None,
            on_status=lambda _: None,
            start_worker=False,
        )

        controller.press("back", ["adb"], now=1.0)
        # Emergency stop happens BEFORE the queued DOWN even started running.
        generation[0] += 1
        controller.release_all(now=1.1, reason="emergency stop")

        while not controller._queue.empty():
            controller.process_item(controller._queue.get_nowait())

        self.assertEqual(executed, [])


class OutputDirectoryAndVideoTests(unittest.TestCase):
    def test_resolve_output_dir_uses_default_when_blank(self) -> None:
        fallback = Path("D:/FallbackDownloads")
        self.assertEqual(resolve_output_dir("", fallback), fallback)
        self.assertEqual(resolve_output_dir("   ", fallback), fallback)
        self.assertEqual(resolve_output_dir("  D:/Captures/AAOS  ", fallback), Path("D:/Captures/AAOS"))

    def test_settings_store_round_trip_and_corrupt_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            settings_path = base / "ccp_settings.json"
            default_dir = base / "DefaultDownloads"
            custom_dir = base / "MyCaptures"

            store = AppSettingsStore(settings_path, default_output_dir=default_dir)
            self.assertEqual(store.load(), [])
            self.assertEqual(store.output_dir, default_dir)

            saved = store.set_output_dir(str(custom_dir))
            self.assertEqual(saved, custom_dir)
            self.assertEqual(store.set_last_serial("LMV600VMcef2395b"), "LMV600VMcef2395b")

            reloaded = AppSettingsStore(settings_path, default_output_dir=default_dir)
            self.assertEqual(reloaded.load(), [])
            self.assertEqual(reloaded.output_dir, custom_dir)
            self.assertEqual(reloaded.last_serial, "LMV600VMcef2395b")

            # Corrupt file falls back cleanly to default_dir with an error message.
            settings_path.write_text("{not-json", encoding="utf-8")
            broken = AppSettingsStore(settings_path, default_output_dir=default_dir)
            errors = broken.load()
            self.assertEqual(len(errors), 1)
            self.assertEqual(broken.output_dir, default_dir)

    def test_screenrecord_start_and_stop_commands(self) -> None:
        remote_mp4 = "/data/local/tmp/aaos_video_20261225_200000.mp4"
        remote_pid = "/data/local/tmp/aaos_video_20261225_200000.pid"

        start_cmd = build_screenrecord_start_command(["adb", "-s", "car1"], remote_mp4, remote_pid)
        self.assertEqual(start_cmd[:4], ["adb", "-s", "car1", "shell"])
        self.assertEqual(len(start_cmd), 5)
        self.assertNotIn("sh", start_cmd[4].split())
        self.assertIn(f"exec screenrecord {remote_mp4}", start_cmd[4])
        self.assertIn(f"echo $$ > {remote_pid}", start_cmd[4])

        stop_cmd = build_screenrecord_stop_command(["adb", "-s", "car1"], remote_pid)
        self.assertEqual(stop_cmd[:4], ["adb", "-s", "car1", "shell"])
        self.assertEqual(len(stop_cmd), 5)
        self.assertIn("kill -2", stop_cmd[4])
        self.assertIn(remote_pid, stop_cmd[4])

    def test_logcat_command(self) -> None:
        self.assertEqual(
            build_logcat_command(["adb", "-s", "car1"]),
            ["adb", "-s", "car1", "logcat", "-v", "threadtime"],
        )

    def test_is_valid_mp4(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            valid = base / "clip.mp4"
            valid.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00")
            self.assertTrue(is_valid_mp4(valid))

            invalid = base / "corrupt.mp4"
            invalid.write_bytes(b"not an mp4 file at all")
            self.assertFalse(is_valid_mp4(invalid))

            self.assertFalse(is_valid_mp4(base / "missing.mp4"))


if __name__ == "__main__":
    unittest.main()

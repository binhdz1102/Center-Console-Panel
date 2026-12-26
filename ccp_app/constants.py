"""Shared constants and static configuration for AAOS Rotary Control Panel."""

from __future__ import annotations

from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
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
MAX_OUTPUT_LINES = 5000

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

# Global ADB subcommands that operate on the host server / all connections
# rather than a single device targeted with `-s <serial>`.
GLOBAL_ADB_SUBCOMMANDS = frozenset(
    {
        "devices",
        "connect",
        "disconnect",
        "kill-server",
        "start-server",
        "version",
        "help",
        "reconnect",
    }
)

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
        "rm",
        "dd",
        "mkfs",
        "wipe",
        "wipe_data",
        "reboot",
        "shutdown",
        "fastboot",
        "flashall",
        "recovery",
        "bootloader",
        "factory_reset",
    }
)
HIGH_RISK_PAIRS = frozenset(
    {
        ("pm", "uninstall"),
        ("pm", "clear"),
        ("pm", "reset"),
        ("adb", "uninstall"),
        ("fastboot", "-w"),
    }
)
MEDIUM_RISK_TOKENS = frozenset({"disconnect", "force-stop", "disable-user"})
MEDIUM_RISK_PAIRS = frozenset({("settings", "put"), ("pm", "disable"), ("am", "kill")})

REPLAY_SPEEDS = ["0.25x", "0.5x", "1x", "1.5x", "2x"]

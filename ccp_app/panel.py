"""Main Tkinter UI panel for AAOS Rotary Control Panel."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from ccp_app.adb import (
    build_logcat_command,
    build_screenrecord_start_command,
    build_screenrecord_stop_command,
    is_valid_mp4,
    is_valid_png,
    png_dimensions,
    subprocess_text_options,
)
from ccp_app.commands import (
    assess_command_risk,
    build_custom_command,
    looks_like_adb_executable,
    parse_adb_devices,
    parse_macro_line,
    parse_macro_wait,
    select_preferred_serial,
)
from ccp_app.constants import (
    ACTION_NAMES,
    APP_DIR,
    COMMANDS,
    CUSTOM_COMMAND_FALLBACK_FILE,
    CUSTOM_COMMAND_PRIMARY_FILE,
    DEFAULT_OUTPUT_DIR,
    DEVICE_AUTO_POLL_INTERVAL_MS,
    GESTURE_PROFILE_FILE,
    ICONS,
    KEY_CODES,
    LONG_PRESS_THRESHOLD_MS,
    MACRO_FILE,
    MAX_OUTPUT_LINES,
    MAX_PROFILE_GESTURES,
    REPLAY_SPEEDS,
    ROTARY_HOLD_INITIAL_DELAY_MS,
    ROTARY_HOLD_MIN_INTERVAL_MS,
    ROTARY_KEYS,
    SAMPLE_COMMANDS_TEXT,
    SAMPLE_MACROS_TEXT,
    SETTINGS_FILE,
    TOOLTIPS,
)
from ccp_app.gestures import (
    GestureProfileStore,
    TouchEventRecorder,
    gesture_adb_command,
    gesture_input_text,
    parse_touch_device,
)
from ccp_app.keys import PhysicalKeyController
from ccp_app.settings import AppSettingsStore, resolve_output_dir


class RotaryControlPanel(tk.Tk):
    """Compact always-on-top Tkinter dashboard for AAOS rotary & ADB testing."""

    # Backward-compatible static aliases used by callers and unit tests.
    _parse_touch_device = staticmethod(parse_touch_device)
    _gesture_input_text = staticmethod(gesture_input_text)
    _gesture_adb_command = staticmethod(gesture_adb_command)
    _png_dimensions = staticmethod(png_dimensions)
    _is_valid_png = staticmethod(is_valid_png)
    _looks_like_adb_executable = staticmethod(looks_like_adb_executable)
    _parse_adb_devices = staticmethod(parse_adb_devices)
    parse_macro_line = staticmethod(parse_macro_line)
    parse_macro_wait = staticmethod(parse_macro_wait)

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
        self.touch_replaying = False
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
        style.configure("Small.TButton", font=("Segoe UI", 7, "bold"), padding=(6, 1))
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
        # Editable combobox: values are filled by auto-connect / "Check devices",
        # and a serial can still be typed by hand.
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

        log_header = ttk.Frame(command_box, style="Panel.TFrame")
        log_header.pack(fill="x")
        ttk.Label(log_header, text="Last command", style="Panel.TLabel").pack(side="left")
        self.clear_log_button = ttk.Button(
            log_header, text="Clear", style="Small.TButton", command=self.clear_output
        )
        self.clear_log_button.pack(side="right", padx=(4, 0))
        self._add_tooltip(self.clear_log_button, "Clear the log console")
        self.copy_log_button = ttk.Button(
            log_header, text="Copy", style="Small.TButton", command=self.copy_output
        )
        self.copy_log_button.pack(side="right")
        self._add_tooltip(self.copy_log_button, "Copy all log console output to clipboard")

        ttk.Label(
            command_box,
            textvariable=self.last_command_var,
            background="#202020",
            foreground="#9be38f",
            font=("Consolas", 8),
        ).pack(anchor="w", pady=(1, 4))

        output_container = ttk.Frame(command_box, style="Panel.TFrame")
        output_container.pack(fill="both", expand=True)
        self.output_scrollbar = ttk.Scrollbar(output_container, orient="vertical")
        self.output = tk.Text(
            output_container,
            height=4,
            wrap="word",
            bg="#111111",
            fg="#eeeeee",
            insertbackground="#eeeeee",
            font=("Consolas", 8),
            relief="flat",
            yscrollcommand=self.output_scrollbar.set,
        )
        self.output_scrollbar.configure(command=self.output.yview)
        self.output_scrollbar.pack(side="right", fill="y")
        self.output.pack(side="left", fill="both", expand=True)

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
        """Immediately stop every running command, macro, replay, and recording."""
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
        original_profile = self.gesture_store.profiles.get(old_name)
        if original_profile is None:
            self.touch_status_var.set("Select a saved profile before renaming it.")
            return
        try:
            new_name = GestureProfileStore.validate_name(self.touch_profile_name_var.get())
            if new_name != old_name and new_name in self.gesture_store.profiles:
                raise ValueError(f"A profile named '{new_name}' already exists.")
        except ValueError as error:
            self.touch_status_var.set(f"Rename failed: {error}")
            return

        updated_profile = dict(original_profile)
        updated_profile["name"] = new_name
        updated_profile["updated_at"] = datetime.now().isoformat(timespec="seconds")
        del self.gesture_store.profiles[old_name]
        self.gesture_store.profiles[new_name] = updated_profile
        try:
            self.gesture_store.save()
        except OSError as error:
            self.gesture_store.profiles.pop(new_name, None)
            self.gesture_store.profiles[old_name] = original_profile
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
        if self.touch_recording or self.touch_replaying:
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

    def _touch_record_worker(self, name: str, adb_base: list[str]) -> None:
        recorder: TouchEventRecorder | None = None
        error = ""
        try:
            capabilities_result = subprocess.run(
                adb_base + ["shell", "getevent", "-lp"],
                capture_output=True,
                timeout=15,
                check=False,
                **subprocess_text_options(),
            )
            if capabilities_result.returncode != 0:
                raise RuntimeError(
                    capabilities_result.stderr.strip() or capabilities_result.stdout.strip() or "getevent capability query failed."
                )
            device_path, x_range, y_range = parse_touch_device(capabilities_result.stdout)

            temp_path = Path(tempfile.gettempdir()) / f"ccp_record_screen_{os.getpid()}_{threading.get_ident()}.png"
            remote_path = f"/data/local/tmp/ccp_record_screen_{os.getpid()}_{threading.get_ident()}.png"
            ok, capture_message = self._capture_png_to_path(adb_base, remote_path, temp_path)
            screen_size = png_dimensions(temp_path) if ok else None
            temp_path.unlink(missing_ok=True)
            if not ok or screen_size is None:
                raise RuntimeError(capture_message)

            rotation_result = subprocess.run(
                adb_base + ["shell", "dumpsys", "input"],
                capture_output=True,
                timeout=15,
                check=False,
                **subprocess_text_options(),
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
                bufsize=1,
                **subprocess_text_options(),
            )
            with self.touch_record_lock:
                self.touch_record_process = process
            started_at = time.monotonic()
            recorder = TouchEventRecorder(screen_size, x_range, y_range, rotation, started_at)
            try:
                self.after(
                    0,
                    lambda: self.touch_status_var.set(
                        f"● RECORDING {device_path} — interact normally on the Android screen, then press Stop."
                    ),
                )
            except tk.TclError:
                pass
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
        try:
            self.after(0, lambda: self._finish_touch_recording(name, screen_size, gestures, error))
        except tk.TclError:
            pass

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
            gesture["command"] = gesture_input_text(gesture)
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
            speed = float(self.replay_speed_var.get().rstrip("x"))
            return speed if speed > 0 else 1.0
        except ValueError:
            return 1.0

    def replay_saved_touch_profile(self) -> None:
        if self.touch_recording or self.touch_replaying:
            return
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

        # Dry-run preview: show the validated plan, then let the user replay at the
        # selected speed, at a slow 0.25x pace, or cancel.
        speed = self._selected_replay_speed()
        total_ms = max(int(g["offset_ms"]) + int(g.get("duration_ms", 1)) for g in gestures)
        estimated_seconds = (total_ms / speed) / 1000
        preview = gestures[:50]
        plan_lines = "\n".join(
            f"  {int(gesture['offset_ms']) / speed / 1000:8.3f}s  [{gesture['type']}]  {gesture_input_text(gesture)}"
            for gesture in preview
        )
        if len(gestures) > len(preview):
            plan_lines += f"\n  … {len(gestures) - len(preview)} more command(s) in {GESTURE_PROFILE_FILE.name}"
        self._append_output(
            f"Replay plan for '{name}': {len(gestures)} command(s), "
            f"about {estimated_seconds:.1f}s at {speed}x:\n{plan_lines}\n"
        )

        message = (
            f"Replay '{name}' on the connected device?\n\n"
            f"{len(gestures)} command(s), about {estimated_seconds:.1f}s at {speed}x.\n"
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

        self.touch_replaying = True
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
        actual_size = png_dimensions(temp_path) if ok else None
        temp_path.unlink(missing_ok=True)
        if not ok:
            self._schedule_finish_touch_replay(f"Replay cancelled: {message}")
            return
        if actual_size != expected_size:
            actual_text = f"{actual_size[0]}×{actual_size[1]}" if actual_size else "unknown"
            self._schedule_finish_touch_replay(
                f"Replay cancelled for safety: profile is {expected_size[0]}×{expected_size[1]}, screen is {actual_text}."
            )
            return
        started = time.monotonic()
        for index, gesture in enumerate(gestures, start=1):
            target = started + (int(gesture["offset_ms"]) / speed) / 1000
            if self.replay_stop_event.wait(max(0.0, target - time.monotonic())):
                self._schedule_finish_touch_replay("Touch replay stopped.")
                return
            scaled_duration = max(1, round(int(gesture.get("duration_ms", 1)) / speed))
            success, error = self._run_replay_process(
                gesture_adb_command(adb_base, gesture, scaled_duration), scaled_duration + 12_000
            )
            if not success:
                finish_msg = (
                    "Touch replay stopped."
                    if self.replay_stop_event.is_set()
                    else f"Replay failed at command {index}: {error}"
                )
                self._schedule_finish_touch_replay(finish_msg)
                return
        elapsed = time.monotonic() - started
        self._schedule_finish_touch_replay(f"Completed '{name}': {len(gestures)} command(s) in {elapsed:.3f}s.")

    def _schedule_finish_touch_replay(self, message: str) -> None:
        try:
            self.after(0, lambda text=message: self._finish_touch_replay(text))
        except tk.TclError:
            pass

    def _finish_touch_replay(self, message: str) -> None:
        self.touch_replaying = False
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
                try:
                    local_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return False, pull.stderr.strip() or pull.stdout.strip() or "Could not pull the device screenshot."
            if not is_valid_png(local_path):
                try:
                    local_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return False, "Screenshot failed. The pulled file was not a valid PNG."
            return True, "OK"
        except FileNotFoundError:
            return False, "adb not found. Set the full adb path or add adb to PATH."
        except subprocess.TimeoutExpired:
            return False, "Screenshot timeout. Check the emulator/device and authorization state."
        except OSError as error:
            return False, f"Screenshot failed: {error}"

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

    def _run_replay_process(self, cmd: list[str], timeout_ms: int) -> tuple[bool, str]:
        try:
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **subprocess_text_options(),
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

    def _build_custom_command(self, command_line: str) -> list[str]:
        return build_custom_command(
            command_line,
            adb_path=self.adb_path_var.get(),
            serial=self.serial_var.get(),
        )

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

    def _load_macros(self, show_log: bool) -> None:
        try:
            if not self.macro_file_path.exists():
                self.macro_file_path.write_text(SAMPLE_MACROS_TEXT, encoding="utf-8")
            macros: dict[str, list[str]] = {}
            errors: list[str] = []
            for line in self.macro_file_path.read_text(encoding="utf-8").splitlines():
                try:
                    parsed = parse_macro_line(line)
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
                wait_ms = parse_macro_wait(step)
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

    def _sleep_interruptible(self, delay_ms: int, generation: int) -> bool:
        """Sleep up to delay_ms unless emergency stop increments generation.

        Returns True if interrupted by emergency stop.
        """
        deadline = time.monotonic() + max(0, delay_ms) / 1000
        while time.monotonic() < deadline and generation == self.command_stop_generation:
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        return generation != self.command_stop_generation

    def _macro_worker(self, name: str, plan: list[tuple[str, list[str] | None, int]]) -> None:
        generation = self._command_generation()
        total = len(plan)
        stopped_message = f"Macro '{name}' stopped by emergency stop."
        for index, (step, cmd, wait_ms) in enumerate(plan, start=1):
            if generation != self.command_stop_generation:
                self._append_output_threadsafe(stopped_message + "\n")
                break
            if cmd is None:
                self._append_output_threadsafe(f"[{index}/{total}] wait {wait_ms} ms\n")
                if self._sleep_interruptible(wait_ms, generation):
                    self._append_output_threadsafe(stopped_message + "\n")
                    break
                continue
            self._append_output_threadsafe(f"[{index}/{total}] $ {step}\n")
            lines, failed, stopped = self._run_tracked_command(cmd, 45, generation)
            if lines:
                self._append_output_threadsafe("\n".join(lines) + "\n")
            if stopped:
                self._append_output_threadsafe(stopped_message + "\n")
                break
            if failed:
                self._append_output_threadsafe(f"Macro '{name}' aborted at step {index}.\n")
                break
        else:
            self._append_output_threadsafe(f"Macro '{name}' finished.\n")

        def finish() -> None:
            self.macro_running = False
            self.macro_run_button.configure(state="normal")

        try:
            self.after(0, finish)
        except tk.TclError:
            pass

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
            and not self.touch_replaying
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
                timeout=15,
                check=False,
                **subprocess_text_options(),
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

        devices = parse_adb_devices(completed.stdout)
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
            title="Choose default folder for screenshots, videos, and logs",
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
                **subprocess_text_options(),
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
                bufsize=1,
                **subprocess_text_options(),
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
            timeout=timeout,
            check=False,
            **subprocess_text_options(),
        )

    def _screenshot_worker(self, adb: list[str], remote_path: str, screenshot_path: Path) -> None:
        ok, message = self._capture_png_to_path(adb, remote_path, screenshot_path)
        result = f"Saved screenshot to: {screenshot_path}" if ok else message
        self._append_output_threadsafe(result + "\n")

    def _run_command_async(self, cmd: list[str], label: str, repeat: int, delay_ms: int, timeout: int = 12) -> None:
        self.last_command_var.set(" ".join(cmd))
        self._append_output(f"\n▶ {label}\n$ {' '.join(cmd)}\n")
        thread = threading.Thread(target=self._run_command_worker, args=(cmd, repeat, delay_ms, timeout), daemon=True)
        thread.start()

    def _run_command_worker(self, cmd: list[str], repeat: int, delay_ms: int, timeout: int) -> None:
        emitted_any = False
        generation = self._command_generation()
        for index in range(repeat):
            if generation != self.command_stop_generation:
                self._append_output_threadsafe("Stopped by emergency stop.\n")
                emitted_any = True
                break
            lines, failed, stopped = self._run_tracked_command(cmd, timeout, generation)
            if lines:
                self._append_output_threadsafe("\n".join(lines) + "\n")
                emitted_any = True
            if stopped:
                self._append_output_threadsafe("Stopped by emergency stop.\n")
                emitted_any = True
                break
            if failed:
                break

            if index < repeat - 1 and delay_ms > 0:
                if self._sleep_interruptible(delay_ms, generation):
                    self._append_output_threadsafe("Stopped by emergency stop.\n")
                    emitted_any = True
                    break

        if not emitted_any:
            self._append_output_threadsafe("OK\n")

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
                **subprocess_text_options(),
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

    def clear_output(self) -> None:
        self.output.delete("1.0", "end")

    def copy_output(self) -> None:
        text = self.output.get("1.0", "end-1c")
        self.clipboard_clear()
        self.clipboard_append(text)
        if self._can_update_idle_status():
            self.last_command_var.set("Copied log output to clipboard")

    def _trim_output_buffer(self) -> None:
        line_count = int(self.output.index("end-1c").split(".")[0])
        if line_count > MAX_OUTPUT_LINES:
            excess = line_count - MAX_OUTPUT_LINES
            self.output.delete("1.0", f"{excess + 1}.0")

    def _append_output(self, text: str) -> None:
        self.output.insert("end", text)
        self._trim_output_buffer()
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

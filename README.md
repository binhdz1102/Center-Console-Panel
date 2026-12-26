# AAOS Rotary Control Panel

A compact Python Tkinter panel for simulating Android Automotive OS rotary input through ADB.

## Preview

<p align="center">
  <img src="preview.png" width="420"/>
</p>

## Features

- Rotate left / right (click for one step, or press and hold to spin continuously)
- Physical button press, hold, and release for center (Enter), Home, Back, and nudge (up, down, left, right) — dispatches real-time `ACTION_DOWN` on press and `ACTION_UP` on release via `cmd car_service inject-key -a down|up`
- Capture device screenshot (`.png`), record device screen video (`.mp4`), and record device `logcat` (`.txt`) to a configurable default save folder (defaults to `Downloads`, remembered across launches)
- Automatic ADB device detection on startup and background hot-plug reconnection (remembers your last selected serial; **Check devices** remains available for manual refresh)
- Repeat and delay controls
- Always-on-top floating window
- Vertically resizable panel while keeping the width compact
- Custom command runner loaded from `comands.txt`
- Macro runner that chains several commands from `macros.txt`
- Automatic touchscreen recording from the connected device (`getevent`)
- Conversion of recorded touches to safe `input touchscreen` commands
- Timed replay of tap, double-tap, long-click, swipe, and two-finger zoom gestures
- Replay speed control (0.25x to 2x) and dry-run preview before replaying
- Emergency stop (**STOP ALL** button or `Esc`) that halts every running command, macro, replay, and touch/video/logcat recording
- Scrollable, bounded log console with **Copy** and **Clear** buttons plus live step-by-step streaming for macros and repeated commands
- Confirmation dialog before dangerous commands or macro steps (`rm`, `reboot`, `pm clear`, `adb uninstall`, …)
- Windows no-terminal launcher via `ccp.pyw`

## Physical button gestures (press, hold, release)

When **Repeat** is `1` (the default), the panel buttons behave like a real physical AAOS center console:

- **Enter, Back, Home, and Nudge (Up/Down/Left/Right)**: pressing a button immediately sends `adb shell cmd car_service inject-key -a down <keycode>`, keeps the key held down on Android for as long as you hold the mouse button (or `Space` / `Enter`), and sends `adb shell cmd car_service inject-key -a up <keycode>` when you release. Short press, long press, and extended hold are handled in real time by AAOS.
- **Rotate Left / Right**: clicking sends one rotary detent; holding continues rotating smoothly until released.
- **Stuck-key safety**: events are strictly serialized (`DOWN` always completes before `UP`), and any held key is automatically released if the window loses focus, closes, or **STOP ALL (`Esc`)** is pressed.
- **Fallback**: on non-AAOS Android devices without `car_service`, releasing a key falls back automatically to `input keyevent` (or `input keyevent --longpress` when held ≥ 500 ms).
- When **Repeat** is greater than `1`, clicking any button sends that many full presses separated by **Delay ms**.

## Touch recording and replay

The **Touch recorder** is embedded in the main panel.

1. Connect and authorize one Android device. Set **Serial** when more than one device is connected.
2. Enter a **Record name**, then click **Record**.
3. Use the real Android touchscreen normally. The recorder listens to the touchscreen event stream automatically; no gesture type needs to be selected.
4. Click **Stop**. Complete touch sessions are classified and converted to `input touchscreen` commands, then saved automatically.
5. Choose a saved profile, pick a **Speed**, then click **Replay**. Edit **Record name** and click **Rename** to rename the selected profile.

Before replaying, the full gesture plan is printed to the log pane and a dialog asks how to continue: **Yes** replays at the selected speed, **No** performs a dry run at a slow 0.25x pace that is easy to follow on the device, and **Cancel** aborts without touching the device.

Profiles are stored in `gesture_profiles.json` beside `ccp.py`. Writes are atomic and loaded data is validated before it can be replayed. Before replay, the program captures the connected screen and cancels if its pixel dimensions do not match the recorded profile.

Recording requires the device build to allow `adb shell getevent`. Two-finger zoom replay uses two concurrent touchscreen swipe commands; support depends on the Android input implementation. Timing is preserved from the recording, subject to normal ADB/device scheduling latency.

## Custom commands

The tool reads extra commands from `comands.txt`. Each command should be written on one line.

Example:

```text
adb shell dumpsys window
adb shell dumpsys meminfo
adb devices
```

After editing `comands.txt`, click **Reload**, choose one command from the dropdown, then click **Run**.

Safety: commands are checked before they run. Commands that can destroy data or device state (`rm`, `wipe`, `reboot`, `fastboot`, `pm uninstall/clear/reset`, `dd`, `mkfs`, …) require an explicit confirmation dialog. Disruptive-but-recoverable commands (`adb disconnect`, `am force-stop`, `pm disable`, `settings put`) only print a caution line in the log.

Notes:

- Blank lines are ignored.
- Lines starting with `#` are ignored.
- If a command starts with `adb`, the tool uses the current `ADB` field.
- If `Serial` is set, the tool automatically adds `-s <serial>` for most `adb` commands.
- `adb devices`, `adb connect`, `adb disconnect`, `adb kill-server`, `adb start-server`, `adb version`, and commands that already include `-s` / `-d` / `-e` are not modified with an extra `-s <serial>`.
- Windows paths with backslashes (e.g. `adb push C:\path\app.apk /sdcard/`) are preserved cleanly when tokenizing commands.
- The command runner uses argument parsing, so simple ADB commands work best. Shell operators such as `>`, `|`, `&&`, and `;` are not intended for this runner.

## Macros

A macro chains several commands (and pauses) in one named entry, loaded from `macros.txt`. Each macro lives on one line:

```text
Name :: command ;; wait 500 ;; command
```

- `;;` separates the steps that run in order, each with the same rules as custom commands (adb path and `-s <serial>` substitution included).
- `wait <milliseconds>` pauses between steps; `wait` is a reserved word.
- Blank lines and `# comments` are ignored.
- After editing `macros.txt`, click **Reload**, pick the macro, then click **Run macro**.
- Dangerous steps are confirmed with a single dialog before the macro starts, and the macro aborts on the first failing step.

Example:

```text
Home then back :: adb shell input keyevent 3 ;; wait 500 ;; adb shell input keyevent 4
```

## Emergency stop

The **STOP ALL** button (or the `Esc` key) immediately halts every running action: repeat sequences, custom commands, macros, touch replay, touch recording, and screen video recording — including terminating the adb subprocess that is currently executing. `Esc` no longer closes the application; use the window close button instead.

## Run

Recommended on Windows, without terminal window:

```bash
pythonw ccp.pyw
```

Or double-click:

```text
ccp.pyw
```

Development mode:

```bash
python ccp.py
```

## Notes

- Drag the bottom edge or bottom-right resize grip to change the panel height.
- The width is locked to keep the panel compact beside Android Studio or an emulator.
- Set `ADB` to a full adb path if `adb` is not available in PATH.
- Screenshots (`aaos_screenshot_yyyyMMdd_HHmmss.png`), recorded videos (`aaos_video_yyyyMMdd_HHmmss.mp4`), and captured logcat files (`aaos_logcat_yyyyMMdd_HHmmss.txt`) are saved to the **Save to** folder (defaults to your computer `Downloads` folder, persisted in `ccp_settings.json`). Use **Browse…** to change the default folder and **Open** to open it directly.
- Screenshot capture first creates the PNG on the Android device, then pulls it to the computer to avoid corrupted PNG output on Windows.
- Screen video recording stops `screenrecord` with `SIGINT` (`kill -2`) inside Android so the MP4 `moov` header is finalized cleanly before `adb pull`.

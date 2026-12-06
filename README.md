# APC Smart Control

[English](README.md) | [Русский](README.ru.md)

APC Smart Control displays telemetry from an APC Smart-UPS SUA1000I over USB HID (Human Interface Device). It reads data in the background, estimates battery charge and runtime, shows HID reports, and lets you send a small set of manual commands.

Verified device: Smart-UPS SUA1000I, VID/PID `051D:0002`, UPS firmware `600.3.I`, USB firmware `1.5`.

## Features

- Displays battery charge, voltage and temperature, output load, input and output voltage, frequency, and status flags
- Estimates charge from battery voltage. The default points are `20 V = 0%` and `27 V = 100%`; you can change them on the Calibration tab
- Estimates runtime from measured load and runtime points
- Rejects implausible sensor spikes and keeps the last valid reading
- Shows the HID report descriptor, decoded fields, and reports
- Keeps the last 120 voltage readings, logs events, and exports a snapshot with history to JSON
- Lets you mute the current alarm, enable or disable audible alarms, and start a quick battery test

The polling interval is 3 seconds by default and can be set from 1 to 60 seconds. The app does not change UPS thresholds, control its output, or shut down Windows.

## Requirements

- Windows 10 or 11
- Python 3.10 or later to run from source or build the app
- An APC Smart-UPS SUA1000I connected over USB with a HID interface

The standalone EXE includes Python and its dependencies. You do not need to install Python to run it.

## Dependencies

The requirements files separate app dependencies from the build tool:

| Package | Purpose | File |
| --- | --- | --- |
| `hidapi>=0.14,<1` | USB HID communication with the UPS | `requirements.txt` |
| `PySide6>=6.8,<7` | Graphical interface | `requirements.txt` |
| `PyInstaller>=6,<7` | Windows EXE builds | `requirements-build.txt` |

## Run from source

In PowerShell, from the project folder, create a virtual environment, install the app dependencies, and run the app:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe .\main.py
```

## Install or use the portable build

To install the app, extract the Setup ZIP and run `Install.cmd`. It copies the app to `%LOCALAPPDATA%\Programs\APC Smart Control` and creates shortcuts on the Desktop and in the Start menu. Administrator rights are not required. To uninstall it, use the **Uninstall APC Smart Control** shortcut in the Start menu.

For the portable build, extract the Portable ZIP to a writable folder and run `APC Smart Control.exe`. The `portable.ini` file stores calibration points; keep it next to the executable when you move the app.

## Documentation

- [Application architecture and HID connection (Russian)](docs/ARCHITECTURE.md)

The `diagnostics` folder contains HID-reading scripts and notes about the verified device. The diagnostic scripts do not send UPS commands.

# 🖴 hdd-verifyme

SMART Drive Checker & Spec Comparison Tool

A cross-platform desktop utility built with **Python** and **PySide6** (`smartmontools` frontend) for inspecting drive SMART telemetry, running firmware self-tests, and performing granular, tolerance-aware comparisons against seller-published drive specification CSVs.

---
## To Do
* The GUI doesn't start extended testing or show progress bars for test cycles. It will read the history of testing though, for both short and long tests from the firmware. For extended testing, use `sudo smartctl -t long /dev/sdX` from a terminal, where X is the actual drive letter. Then using use poll_smart.py to check time remaining.
https://github.com/adamulp/hdd-verifyme/blob/main/poll_smart.py
* Implement destructive write testing.
* Add read-testing at OS level to confirm SMART results without re-writing to the firmware history.
* Highlight rows which depend on self-test if self-tests have never been performed.
* Add optional rows to display basic partition data.
* Add test for measuring sustained read speed.
* Add destructive testing to measure sustained write speed using ones/zeros or randomized data from a pretest seed.
* Add link testing feature and stats on system SATA revision vs. drive characteristics.
* Cache smartmontools data during session and update display when switching between devices.
* Expand scope of localizations to include include output values from testing.
* Add feature to compare two or more drives.
* Test on OSs other than linux.

---

## Key Features

* **Live SMART Inspection:** Reads drive identity, health status, temperature, power-on counters, and raw/normalized SMART attribute tables via `smartctl --json`.
* **Granular CSV Spec Comparison:** Drag-and-drop a published specification CSV anywhere onto the window to compare live hardware telemetry against advertised metadata and SMART attributes by hex ID.
* **Configurable Verification Tolerances:** Distinguishes exact matches from expected shipping/testing deltas (e.g., `+0` to `+24h` power-on hours, power cycles, or vendor-packed telemetry) via `drive_verifier.toml` or the built-in **Settings** editor.
* **On-Demand Firmware Self-Tests & History:** Trigger short SMART self-tests and inspect logged self-test history entries converted to local timestamps.
* **Modular TOML Localization:** Auto-detects the OS locale and allows creating or editing language packs (`locales/<lang>.toml`) directly in the UI.
* **Audit Export:** Export the full side-by-side comparison report to CSV.

---

## Prerequisites

1. **Python 3.11+** (Python 3.11 or newer includes `tomllib` in the standard library).
2. **`PySide6`** (`pip install PySide6`).
3. **`smartmontools`** (`smartctl` available on your system `PATH`).

---

# Installation & Setup by Operating System

In general, if you're not using a package manager, you can download the latest release from the smartmontools repository on GitHub:
https://github.com/smartmontools/smartmontools/releases

---

## Installation with package managers or alternative download sources

### 1. Ubuntu / Debian Linux

#### Install `smartmontools` and Python dependencies
```bash
sudo apt update
sudo apt install -y smartmontools python3 python3-pip python3-venv libxcb-cursor0
```

*(Optional)* Create and activate a virtual environment, then install PySide6:
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install PySide6
```

#### Privilege Handling on Linux
Reading SMART registers and running firmware self-tests requires elevated privileges:
* When running as a standard desktop user, the app automatically uses **`pkexec`** (Polkit) for GUI password prompts when scanning drives, starting a self-test, or viewing self-test history.
* If `pkexec` is unavailable or dismissed, it falls back to a built-in password prompt backed by `sudo -S`.

#### Run the Application
```bash
python3 drive_verifier.py
```

---

### 2. Windows (Windows 10 / 11)

#### Install `smartmontools`
Install using **winget** (recommended) or **Chocolatey**:
```powershell
# Using winget
winget install -e --id smartmontools.smartmontools

# Or using Chocolatey
choco install smartmontools
```
Alternatively, download the official Windows installer from [smartmontools.org](https://www.smartmontools.org/) and ensure `C:\Program Files\smartmontools\bin` is added to your system `PATH`.

#### Install Python & PySide6
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install PySide6
```

#### Privilege & Device Path Notes on Windows
* **Run as Administrator:** Windows blocks raw ATA/NVMe pass-through queries from non-elevated processes. Launch PowerShell or Command Prompt **as Administrator** before starting the app.
* **Device Identifiers:** If auto-detection lists Linux-style paths or does not list your drive, type the Windows physical drive identifier directly into the **Target Device** box (for example, `\\.\PhysicalDrive0`, `\\.\PhysicalDrive1`, or `/dev/sda` as mapped by `smartctl --scan`).

#### Run the Application
```powershell
python drive_verifier.py
```

---

### 3. Apple macOS (Apple Silicon & Intel)

#### Install `smartmontools`
Install using **Homebrew** or **MacPorts**:
```bash
# Using Homebrew
brew install smartmontools

# Or using MacPorts
sudo port install smartmontools
```

#### Install Python & PySide6
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install PySide6
```

#### Privilege & Driver Notes on macOS
* **Elevated Execution:** macOS does not ship with Polkit (`pkexec`). Run the application with `sudo` or enter your administrator password when prompted by the app's fallback `sudo` dialog:
  ```bash
  sudo .venv/bin/python drive_verifier.py
  ```
* **Device Paths & External Enclosures:** Internal drives typically use `/dev/disk0`, `/dev/disk1`, etc. Keep in mind that macOS limits low-level ATA SMART attribute exposure on Apple Silicon internal NVMe controllers (which report NVMe health logs rather than legacy ATA attribute tables) and requires a compatible SAT driver for certain external USB enclosures.

---

## Published CSV Specification Format

To compare a physical drive against advertised or pre-shipment specs, drop a `.csv` file with the columns `record_type,key_or_id,name,current,worst,thresh,raw_hex,raw_dec,notes` onto the window:

```csv
record_type,key_or_id,name,current,worst,thresh,raw_hex,raw_dec,notes
meta,model,ST4000VN008-2DR166,,,,,,
meta,serial_number,ZGY12345,,,,,,
meta,firmware,SC60,,,,,,
meta,capacity_gb,4000.8,,,,,,
meta,power_on_hours,12450,,,,,,
smart,05,Reallocated Sectors Count,100,100,10,000000000000,0,Must remain 0
smart,09,Power-On Hours,86,86,0,0000000030A2,12450,Allowed +24h delta
smart,C5,Current Pending Sector Count,100,100,0,000000000000,0,Must remain 0
```

---

## Configuration & Localization

* **`drive_verifier.toml`:** Automatically created on first launch in the application directory. Stores UI preferences (`language`, `allow_tolerances`, `table_zoom_percent`) as well as per-field `[meta_tolerances.*]` and `[smart_tolerances.*]` rules (`exact`, `delta`, or `ignore`).
* **`locales/<lang>.toml`:** Stores localized UI strings. Open **Settings... → Localization** in the app to switch languages, edit translations, or scaffold a new language file from the English baseline keys.

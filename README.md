# TRACKR HEART RATE – Training App

A desktop training application for the **TRACKR HEART RATE** chest strap. An advanced detection algorithm gives you accurate real-time heart rate data, so you can train more efficiently and perform at your best.

The app connects to the strap over **Bluetooth LE** or **ANT+**. It shows a live heart rate chart coloured by training zone, and records each session with Start, Pause, Resume and Stop controls.

<img width="1322" height="872" alt="image" src="https://github.com/user-attachments/assets/b84c2828-30d4-4fc5-b85a-8f389f7f1cdc" />


---

## Contents

- [Features](#features)
- [Requirements](#requirements)
- [Installation](#installation)
- [Quick start](#quick-start)
- [Command-line options](#command-line-options)
- [Using the app](#using-the-app)
- [Detection algorithm](#detection-algorithm)
- [Training metrics and formulas](#training-metrics-and-formulas)
- [Session files](#session-files)
- [Session database](#session-database)
- [Architecture](#architecture)
- [Troubleshooting](#troubleshooting)
- [Limitations](#limitations)
- [Change log](#change-log)

---

## Features

| Area | What you get |
|---|---|
| **Connectivity** | Bluetooth LE (standard Heart Rate Service), ANT+ (Heart Rate profile), and a built-in simulator for testing without hardware |
| **Detection algorithm** | Five-stage processing of the raw beat-to-beat (R-R) intervals: physiological gate, adaptive artifact rejection, missed-beat repair, sensor fusion and adaptive smoothing |
| **Session control** | **Start**, **Pause**, **Resume** and **Stop** buttons; the space bar also pauses and resumes |
| **Real-time chart** | Heart rate line coloured by zone, zone bands with bpm ranges, a target-time marker and pause markers |
| **Customizable period** | The chart's time axis equals the training time in minutes (**default 50**), and you can change it at any time, even during a session |
| **Live dashboard** | Heart rate, zone, % of max HR, elapsed and remaining time, average and peak HR, HRV (RMSSD), signal quality, training load (TRIMP), calories and time in zone |
| **Alerts** | Optional high heart rate alarm and a notification when the target training time is reached |
| **Auto-connect** | A saved Bluetooth strap is connected as soon as the app opens, so live heart rate and the sensor battery level show before you press Start. The link reconnects automatically if it drops |
| **Sensor battery** | The strap's battery level is shown live and checked every minute, with a warning at 15% |
| **Adjustable layout** | Drag the divider to make the settings panel wider or narrower; the width is saved in the config. Real-time values are shown at 70% of the heart rate size and adapt to the window width |
| **Birthday-based age** | Enter your birthday once; your age is calculated from it every time, so max HR, zones and calories stay correct after each birthday without editing settings |
| **Saved config** | **Save Config** stores your name, birthday and other athlete details, sensor and session settings; they load automatically the next time you open the app |
| **Session database** | `trackr_db.py` combines all session CSV files into one SQLite database with summaries, every sample, weekly totals and a fitness / fatigue report, as the base for long-term performance tracking |
| **Session report** | Every session is saved as a CSV of all samples and a PNG report with name, birthday, sex, weight, date and time, session summary, the HR chart and time-in-zone percentages |

---

## Requirements

- **Python 3.10 or newer** (on Windows, 3.13 or 3.14 is recommended; see [If `pip install bleak` fails](#if-pip-install-bleak-fails))
- **Tkinter**, which ships with Python on Windows and macOS (see below for Linux)
- **matplotlib** and **numpy**
- For Bluetooth: **bleak** and a computer with Bluetooth 4.0 or newer
- For ANT+: **openant** and an ANT+ USB stick (for example a Garmin USB-m or USB2 stick)

| Package | Needed for | Required |
|---|---|---|
| `matplotlib`, `numpy` | GUI and chart | Yes |
| `bleak` | Bluetooth LE | Only for Bluetooth |
| `openant` | ANT+ | Only for ANT+ |

---

## Installation

```bash
# 1. (Recommended) create a virtual environment
python -m venv .venv
# Windows:  .venv\Scripts\activate
# macOS / Linux:  source .venv/bin/activate

# 2. Install the required packages
pip install matplotlib numpy

# 3. Install the connectivity you need
pip install bleak        # Bluetooth LE
pip install openant      # ANT+
```

### If `pip install bleak` fails

Current bleak (3.x) needs **Python 3.10 or newer**. Check your version with `python --version` (on Windows: `py --list` shows every installed Python).

| Error message contains | Cause | Fix |
|---|---|---|
| `Microsoft Visual C++ 14.0 or greater is required`, `Failed building wheel for winrt-…`, or `CMake` errors (Windows) | Your Python is too new for bleak's Windows parts. They have no ready-made package for Python 3.15 yet, so pip tries to compile them | Install **Python 3.13 or 3.14 (64-bit)** from python.org, then use it: `py -3.13 -m pip install bleak matplotlib numpy` and run the app with `py -3.13 trackr_hr.py` |
| `externally-managed-environment` (Linux, macOS Homebrew) | The system Python does not allow pip installs | Use a virtual environment (see [Installation](#installation)) and install inside it |
| `Failed building wheel for dbus-fast` or `gcc` / `Python.h` errors (Linux, especially Raspberry Pi with a 32-bit OS) | No ready-made package for your processor, so pip compiles it | `sudo apt install build-essential python3-dev`, then install again; or use a 64-bit OS |
| `No matching distribution found for bleak` | Python older than 3.10, or a very old pip | Install Python 3.10+; run `python -m pip install --upgrade pip` |
| Install succeeds but the app says *"Bluetooth needs the bleak package"* | bleak went into a different Python than the one running the app | Install and run with the same interpreter: `python -m pip install bleak` then `python trackr_hr.py` |

Bluetooth is optional: if bleak won't install, the app still runs with **ANT+** or the **Simulator**.

### Platform notes

**Windows**
- Tkinter is included with the python.org installer.
- Bluetooth works through the built-in Windows Bluetooth stack; no pairing in Windows Settings is needed.
- For ANT+, the stick may need a WinUSB driver. Installing it with [Zadig](https://zadig.akeo.ie/) is the usual way.

**macOS**
- Use the python.org installer or Homebrew (`brew install python-tk`).
- On the first Bluetooth scan, macOS asks for Bluetooth permission for your terminal or IDE; allow it.
- On macOS, devices are identified by a UUID instead of a MAC address. This is normal.

**Linux**
- Install Tkinter: `sudo apt install python3-tk` (Debian/Ubuntu) or `sudo dnf install python3-tkinter` (Fedora).
- Bluetooth uses BlueZ; make sure the `bluetooth` service is running.
- For ANT+ without root, add a udev rule for the stick, for example:
  ```
  SUBSYSTEM=="usb", ATTRS{idVendor}=="0fcf", MODE="0666"
  ```
  Save it as `/etc/udev/rules.d/99-ant.rules`, then run `sudo udevadm control --reload` and replug the stick.

---

## Quick start

```bash
# Try the app without a strap
python trackr_hr.py --source sim

# Use your TRACKR strap over Bluetooth
python trackr_hr.py

# Use your TRACKR strap over ANT+
python trackr_hr.py --source ant
```

1. Moisten the strap's electrodes and put it on. The strap wakes up when it detects your heartbeat.
2. Pick the **Connection** type and enter your name and athlete details.
3. Set the **Training time**; the default is 50 minutes.
4. Press **Save Config** so your settings are there next time (you only need to do this once, or when something changes).
5. Press **Start**.

---

## Command-line options

All options are optional. They preset the fields in the app **for that run only**, overriding the saved config. They are not written to the config unless you press **Save Config**. Defaults apply when neither the saved config nor an option sets a value.

| Option | Default | Description |
|---|---|---|
| `--config PATH` | `~/.trackr_hr/config.json` | Config file to load and save; use one file per athlete if several people share the computer |
| `--name NAME` | empty | Athlete name |
| `--source {ble,ant,sim}` | `ble` | Connection type selected at startup |
| `--address ADDR` | auto | Bluetooth address (Windows/Linux) or UUID (macOS) of the strap |
| `--ant-id N` | `0` | ANT+ device ID; `0` connects to the first strap found |
| `--minutes M` | `50` | Training time and chart display period, in minutes |
| `--birthday YYYY-MM-DD` | empty (age 30 used) | Athlete birthday. Age is calculated from it and used to estimate max HR and calories. Must be a valid date giving an age of 10–100, otherwise the app exits with an error |
| `--rest-hr N` | `60` | Resting heart rate (bpm) |
| `--max-hr N` | auto | Maximum heart rate; if omitted it is estimated from the age calculated from the birthday |
| `--weight KG` | `70` | Body weight, used for calories |
| `--sex {m,f}` | `m` | Used for training load and calories |
| `--alert-hr N` | off | Beep when heart rate goes above this value |

Examples:

```bash
python trackr_hr.py --source ble --minutes 60 --birthday 1990-05-14 --rest-hr 55 --max-hr 186 --weight 68 --alert-hr 175
python trackr_hr.py --minutes 30                      # saved settings, but a 30-minute session today
python trackr_hr.py --config ~/athletes/nok.json      # a second athlete with their own config
```

> `--age` has been replaced by `--birthday`. Using `--age` now gives the error `unrecognized arguments: --age`.

---

## Using the app

### Window layout

| Area | Contents |
|---|---|
| **Header** | Connection status (for example `● Connected (BLE)`) and session state badge: `READY`, or `● RECORDING` / `❚❚ PAUSED` with the elapsed training time |
| **Left panel** | Sensor, athlete and session settings, the Start / Pause / Resume / Stop buttons and **Save Config**. Drag the divider on its right edge to change its width (260–600 px) |
| **Heart rate card** | Large live heart rate in the current zone colour, with zone name and % of max HR |
| **Metric cards** | Sensor battery, Remaining, Avg HR, Peak HR, HRV (RMSSD), Signal, Training load, Calories. Values are 70% of the heart rate size; in a narrow window the cards reflow into 3 columns and shrink to fit |
| **Chart** | Real-time heart rate against training time |
| **Time in zone** | Coloured bar and per-zone totals |
| **Status bar** | Connection messages, alerts and save locations |

### 1. Connect the strap

| Connection | How to use |
|---|---|
| **Bluetooth LE** | Press **Scan** to list nearby heart rate straps (a TRACKR strap is listed first), then pick yours. If you leave the device field empty, the app connects to the best strap it finds when you press Start. |
| **ANT+** | Plug in the ANT+ stick. Leave **ANT+ ID** at `0` to use the first strap found, or enter the strap's device ID to always use that one (useful in a gym with several straps). |
| **Simulator** | No hardware needed. Plays a repeating 2-minute workout (warm-up, intervals, cool-down) with injected noise and missed beats, so you can see the algorithm work. |

**Automatic connection:** when a Bluetooth strap is chosen (by Scan or from the saved config), the app connects to it right away, also when the app starts, and shows live heart rate, zone and battery level before you press **Start**. It stays connected between sessions, so you can check that the strap reads correctly before training. Choosing another strap or connection type disconnects it and connects the new one.

- If the strap is not on yet, the status bar shows *"Waiting for the heart rate strap…"* and the app keeps trying every few seconds. Put the strap on with moistened electrodes, and the heart rate appears.
- **ANT+**, the **Simulator**, and Bluetooth without a chosen strap connect when you press **Start** and disconnect at **Stop**, as before.
- To turn automatic connection off, set `"auto_connect": false` in the config file.

### 2. Enter athlete settings

**Name** is printed on the session report and added to the session file names. Birthday, resting HR, max HR, weight and sex determine your heart rate zones, training load and calories. The zone bands on the chart update as you type. Leave **Max HR** blank to estimate it from your age.

| Field | Valid values | Notes |
|---|---|---|
| **Birthday (YYYY-MM-DD)** | A real date, for example `1990-05-14`, giving an age of 10–100 | Your age in whole years is calculated from it (on today's date) and shown next to the field, for example `age 36` |
| Resting HR | 30–120 bpm | |
| Max HR (blank=auto) | 120–230 bpm, or blank | Blank: estimated from the calculated age |
| Weight (kg) | 30–250 | |
| Sex | Male / Female | |

- **Blank birthday:** the app uses a default age of 30 and shows `age 30 (default)` next to the field.
- **Invalid birthday** (wrong format such as `14/05/1990`, an impossible date such as `1990-02-30`, or an age outside 10–100): the field shows `invalid date`. **Start** and **Save Config** show an error until it is fixed.
- The age is recalculated every time the settings are applied and at **Start**, so it moves on by itself after each birthday.

Settings are locked during a session so the numbers stay consistent. Only **Training time** and **HR alert** can be changed while recording.

### Saving your settings (Save Config)

Press **Save Config** to store the current settings. The button briefly shows **✓ Saved**, and the status bar shows where the file was written. The next time you open the app, the saved settings are loaded automatically and the status bar shows `Loaded saved config from …`.

| Saved | Not saved |
|---|---|
| Name, birthday, resting HR, max HR, weight, sex | Session data (that goes into the session files) |
| | The calculated age (it is worked out from the birthday each time) |
| Connection type, chosen Bluetooth strap, ANT+ ID | |
| Training time, HR alert | |
| Settings panel width, automatic connection on/off | |

- Settings are checked before saving; if a value is out of range, an error explains which one.
- Changes are **not** saved automatically. If you change a setting and close the app without pressing Save Config, the previous saved settings load next time.
- The config is stored in `~/.trackr_hr/config.json` (on Windows `C:\Users\<you>\.trackr_hr\config.json`). It is plain JSON, so you can also edit or back it up. If the file is damaged, the app starts with default settings and says so in the status bar; pressing Save Config writes a fresh file.
- A remembered Bluetooth strap is connected automatically when the app opens, without scanning.
- **Config files from an earlier version** stored `"age"` instead of `"birthday"`. The old `age` value is ignored. At startup the status bar shows *"Loaded saved config. Age is now taken from your birthday: please enter it (YYYY-MM-DD) and press Save Config."* Until you do, age 30 is used. An invalid `birthday` value in the file is cleared to blank.
- **Settings panel width:** drag the divider, then press **Save Config**. The width is stored as `panel_width` (260–600 pixels); you can also type a value in the config file.

Example `config.json`:

```json
{
  "name": "Somchai Jaidee",
  "source": "ble",
  "device": "TRACKR HR (C4:7F:51:2A:90:1B)",
  "device_address": "C4:7F:51:2A:90:1B",
  "ant_id": 0,
  "birthday": "1984-03-02",
  "rest_hr": 52,
  "max_hr": null,
  "weight": 64.5,
  "sex": "f",
  "minutes": 50,
  "alert_hr": 170,
  "panel_width": 300,
  "auto_connect": true
}
```

### 3. Session controls

| Button | Available when | What it does |
|---|---|---|
| **▶ Start** | Ready | Clears the previous session and starts recording (connects the sensor first if it is not connected yet) |
| **❚❚ Pause** | Recording | Stops the clock, training load and calories. The live heart rate keeps updating and a dotted marker is drawn on the chart |
| **▶ Resume** | Paused | Continues recording from where you paused |
| **■ Stop** | Recording or paused | Asks for confirmation, saves the session and shows a summary. An assigned Bluetooth strap stays connected; other connections are closed |

**Space bar** toggles Pause and Resume (when the cursor is not in a text field).

Paused time is not counted. Elapsed time, the chart's time axis, time in zone, training load and calories reflect active training only.

Closing the window during a session asks whether to save it first.

### 4. Real-time chart

- **X axis:** training time in minutes, from 0 to the **Training time** you set (default 50).
- **Y axis:** heart rate in bpm. It covers resting HR to max HR and expands if your heart rate goes outside that range.
- **Line colour:** the zone of each moment (grey Z1, blue Z2, green Z3, amber Z4, red Z5).
- **Zone bands:** shaded backgrounds labelled with zone names and bpm ranges.
- **Dashed vertical line:** the target training time.
- **Dotted vertical lines:** places where you paused.
- **Grey shaded band ("no signal"):** a period of 10 seconds or more when no data arrived from the strap. The line is not drawn across any gap longer than 5 seconds, so a dropout is never shown as a flat line.

**Changing the display period:** edit **Training time (min)** at any time, and the chart rescales immediately. For example, set 30 for a short interval session or 90 for a long ride. If you train past the target, the app beeps, shows a message, and the chart keeps extending. The Remaining card then shows overtime as `+mm:ss` in green.

### 5. Dashboard metrics

| Metric | Meaning |
|---|---|
| **Heart rate** | Filtered heart rate from the detection algorithm. It turns red when above your HR alert |
| **Zone · % max** | Current zone and heart rate as a percentage of max HR |
| **Sensor battery** | The strap's battery level (Bluetooth Battery Service, read at connection and every 60 s; ANT+ when the strap reports it). Green above 50%, amber 21–50%, red 20% or less, with a status bar warning at 15%. Shows `--` if the strap does not report its battery |
| **Remaining** | Time left to your target; overtime is shown as `+mm:ss` in green. The elapsed time is shown in the header badge while recording |
| **Avg HR / Peak HR** | Average and highest heart rate while recording |
| **HRV (RMSSD)** | Heart rate variability from clean beats only. Higher at rest usually means better recovery; it naturally drops during hard effort. Shows `--` for the first seconds while the strap's R-R data is checked, and `n/a` if the strap does not send real beat-to-beat data (see [Detection algorithm](#detection-algorithm)) |
| **Signal** | Signal quality: green ≥ 70%, amber 40–69%, red < 40%. "No contact" means the strap has lost skin contact |
| **Training load** | Cumulative Banister TRIMP for the session |
| **Calories** | Estimated energy burned (kcal) |
| **Time in zone** | Time and share spent in each zone |

If no data arrives for about 6 seconds, the heart rate shows `--` and the header shows `● No signal`.

---

## Detection algorithm

The strap sends both its own heart rate value and the raw time between heartbeats (R-R intervals). Instead of only showing the strap's number, the app processes every R-R interval in the stages below.

**Stage 0: R-R data check.** Before trusting the R-R data, the app checks it during the first 15–30 seconds of a session. Until the check is done, heart rate comes from the strap.

- **Units (Bluetooth):** the Bluetooth Heart Rate standard sends R-R in units of 1/1024 second. Some straps send milliseconds instead, which would make the heart rate read about 2.4% (around 3 bpm) too high. The app compares the R-R-derived heart rate with the strap's own value. If they only match when read as milliseconds, the R-R values are corrected automatically, and the status bar says so.
- **Beat-to-beat check:** real R-R intervals are almost never identical many times in a row. If more than half of consecutive values repeat, the strap is resending a value calculated from its averaged heart rate rather than measuring each beat. The app then uses the strap's heart rate directly, skips stages 1–5, and shows HRV as `n/a`, because HRV from such data would be meaningless.
- **No R-R data:** straps that send heart rate only are handled the same way.

The result of the check is saved in every CSV row (`rr_status`, `rr_scale`).

Stages 1–5 run when the strap sends real beat-to-beat R-R data:

1. **Physiological gate:** intervals outside 270–2000 ms (about 30–220 bpm) are rejected as impossible.
2. **Adaptive median gate:** each beat is compared with the median of the last 16 clean beats. Beats more than 20% away are rejected as artifacts (extra or ectopic beats, strap movement, static). During the first few beats, the strap's own heart rate is used as the reference. After three rejections in a row, the tolerance widens and the reference resets, so a real, sudden change such as a sprint start is followed instead of being blocked.
3. **Missed-beat repair:** an interval about 2× or 3× the median means the strap missed one or two beats. The interval is split into equal beats instead of being thrown away. Repaired beats are excluded from HRV.
4. **Sensor fusion:** the heart rate from clean beats is blended with the strap's own value, weighted by a **confidence score** (0–100%). The score combines skin contact, the recent rejection rate and how stable the rhythm is. This is the **Signal** value on the dashboard.
5. **Adaptive smoothing:** a Kalman-style filter smooths the result. It reacts faster when heart rate is changing quickly and smooths harder when the rhythm is steady or the signal is poor.

**Result:** a stable reading that ignores spikes and dropouts but still follows real changes within about 2 seconds. In simulator tests with injected noise spikes and missed beats, the reading started at the correct heart rate, gave realistic HRV values, and followed a jump from 120 to 165 bpm in about 2 seconds.

**Tested with a real session:** a 51-minute session recorded with a TRACKR strap that sends R-R in milliseconds and repeats values was replayed through the app. The millisecond units were detected after 15 seconds and the repeated values after 20 seconds. From then on the heart rate matched the strap exactly (average 129, peak 162 bpm), where the previous version had shown about 3 bpm too high (average 132, peak 166).

---

## Training metrics and formulas

### Max heart rate

If **Max HR** is blank, it is estimated with the Tanaka formula:

```
Max HR = round(208 − 0.7 × age)
```

### Age from birthday

```
age = today.year − birth.year − (1 if today's (month, day) is before the birthday's (month, day) else 0)
```

Age is in whole years on the current date. A 29 February birthday counts as passed from 1 March in non-leap years. If the birthday is blank, age 30 is used. The age calculated this way is used in the Max HR estimate and the calorie formula.

For the most accurate zones, enter a max HR measured in a field test.

### Heart rate zones (Karvonen / heart rate reserve)

```
HRR fraction = (HR − resting HR) / (max HR − resting HR)
```

| Zone | % of HRR | Purpose | Example (age 30 from birthday, rest 60, max 187) |
|---|---|---|---|
| Z1 Recovery | 50–60% | Warm-up, recovery | 124–136 bpm |
| Z2 Endurance | 60–70% | Aerobic base, fat burning | 136–149 bpm |
| Z3 Tempo | 70–80% | Aerobic fitness | 149–162 bpm |
| Z4 Threshold | 80–90% | Lactate threshold | 162–174 bpm |
| Z5 VO2max | 90–100% | Maximum effort | 174–187 bpm |

Heart rate below Z1 is shown as **Warm-up** and counted in Z1.

### Training load (Banister TRIMP)

```
TRIMP += minutes × HRR × 0.64 × e^(b × HRR)      b = 1.92 (male), 1.67 (female)
```

As a rough guide, an easy 50-minute session scores about 30–60, and a hard 50-minute interval session can score 100 or more.

### Calories (Keytel et al., 2005)

```
Male:   kcal/min = (−55.0969 + 0.6309·HR + 0.1988·weight + 0.2017·age) / 4.184
Female: kcal/min = (−20.4022 + 0.4472·HR − 0.1263·weight + 0.0740·age) / 4.184
```

`age` is the age calculated from the birthday.

### HRV (RMSSD)

The root mean square of successive differences between clean, consecutive R-R intervals, over the last 60 beats. Rejected and repaired beats are excluded.

---

## Session files

When you press **Stop**, the session is saved in a `trackr_sessions` folder inside the folder you started the app from:

```
trackr_sessions/
├── session_20261021_094620_Somchai_Jaidee.csv    # every sample
└── session_20261021_094620_Somchai_Jaidee.png    # session report image
```

The file name is the session start time followed by the athlete's name (spaces become `_`; names in any language, such as Thai, are kept). Without a name, the file is just `session_<date>_<time>`. A summary window shows the athlete, duration, average and peak HR, training load, calories, time in each zone, and where the files were saved. If no heart rate data was recorded, nothing is saved.

### Session report (PNG)

![Session report example](trackr_session_report_example.png)

The report image is made for sharing with a coach or keeping as a training record. It contains:

| Section | Contents |
|---|---|
| **Header** | TRACKR title, resting HR and max HR used for the zones |
| **Athlete** | Name, birthday (for example `14 May 1990`, or `—` if not entered), sex, weight |
| **Date / time** | Session date with start and end time (both dates shown if the session crosses midnight) |
| **Summary** | Active duration, average HR, peak HR, training load (TRIMP), calories |
| **Heart rate chart** | Full session, coloured by zone, with zone bands, target-time line, pause markers and the peak marked |
| **Time in zone** | Coloured bar with the percentage of each zone, plus the per-zone percentage, time and bpm range |

The report is drawn separately from the window, so it always has the same size and layout (about 1690 × 1120 pixels) whatever the window size. If the image cannot be created, the CSV is still saved and a warning is shown.

### CSV columns

One row per sensor packet (one or two per second, depending on the strap) while recording; paused time is not recorded. The last three columns were added in the R-R data check update; older session files do not have them.

| Column | Description |
|---|---|
| `time` | Date and time of the sample (ISO 8601, milliseconds) |
| `elapsed_s` | Active training time in seconds |
| `hr_filtered` | Heart rate from the detection algorithm (bpm) |
| `hr_device` | Heart rate reported by the strap itself (bpm) |
| `confidence` | Signal confidence, 0–1 |
| `rmssd_ms` | HRV (RMSSD) in ms; empty until enough clean beats |
| `zone` | Zone 1–5 |
| `trimp` | Cumulative training load |
| `kcal` | Cumulative calories |
| `rr_accepted_ms` | Accepted R-R intervals in this packet, space-separated (ms) |
| `rr_rejected` | Number of R-R intervals rejected in this packet |
| `contact` | Skin contact: `True`, `False`, or empty if not reported |
| `rr_received_ms` | R-R values as received from the strap in this packet, after unit correction (ms) |
| `rr_status` | Result of the R-R data check: `checking`, `ok` (real beat-to-beat data), `synthetic` (not beat-to-beat; strap HR used) or `no_rr` |
| `rr_scale` | Unit correction applied to R-R: `1.0` (standard 1/1024 s) or `1.024` (strap sends milliseconds) |

The CSV opens directly in Excel, Google Sheets, or pandas:

```python
import pandas as pd
df = pd.read_csv("trackr_sessions/session_20261020_081737.csv")
print(df[["elapsed_s", "hr_filtered"]].describe())
```

---

## Session database

`trackr_db.py` combines the session CSV files into one SQLite database (`trackr.db`), the data layer for tracking training performance over weeks and months. It needs only the Python standard library.

### Commands

```bash
python trackr_db.py import trackr_sessions/          # import every session_*.csv (folders are searched recursively)
python trackr_db.py list                             # one line per session
python trackr_db.py weekly                           # weekly totals per athlete
python trackr_db.py hrr                              # heart rate recovery tests (--valid: valid tests only)
python trackr_db.py fitness --days 28                # fitness / fatigue / form by day
python trackr_db.py athlete "Theerawat Ramchuen" --age 62 --sex m --weight 70 --rest-hr 52
python trackr_db.py recalc --athlete "Theerawat Ramchuen"
python trackr_db.py remove 12                        # delete session 12 and its samples
```

All commands accept `--db PATH` to use another database file, and `list`, `weekly`, `fitness` and `recalc` accept `--athlete NAME`.

| Command | What it does |
|---|---|
| `import PATHS…` | Imports CSV files, folders or wildcards. `--athlete NAME` sets the athlete when the file name has none; `--force` re-imports files already in the database; `--no-samples` stores summaries only |
| `athlete NAME [options]` | Shows or sets an athlete's profile (`--age`, `--sex m/f`, `--weight`, `--rest-hr`, `--max-hr`, `--auto-max` to estimate max HR from age again) |
| `recalc` | Recalculates zones, TRIMP, calories and HR recovery from the stored samples with the current profiles. Run it after changing a profile, for example when your resting HR improves |
| `list` / `weekly` / `hrr` / `fitness` | Reports (see below) |
| `remove IDS…` | Deletes sessions |

### How import works

- **Safe to run again:** each file is identified by its content (SHA-256). Files already imported are skipped, so you can simply run `import trackr_sessions/` after every training session. A changed copy of a session that is already in the database replaces it and keeps its session id.
- **Athlete:** taken from the file name (`session_20261024_131203_Theerawat_Ramchuen.csv` → "Theerawat Ramchuen"), or `Unknown` if the file name has no name.
- **Athlete profile:** zones, TRIMP and calories are recalculated for every session from the athlete's profile, using the same formulas as the app, so all sessions are comparable. The profile comes from the `athlete` command or, if not set, from the app's saved config (`~/.trackr_hr/config.json`) when the name matches. Without a profile, the values the app recorded in the CSV are kept (`metrics_source = csv`).
- **Older session files are corrected:** files recorded before the app's R-R data check (no `rr_status` column) are checked for the same strap problems the app now detects. If the strap sent R-R in milliseconds or not beat-to-beat, the strap's heart rate is used (`corrected = 1`), and HRV values from that file are not stored. For the 24 Oct 2026 session this gives average 129 / peak 162 bpm instead of the 132 / 166 shown at the time.
- **Bad files:** a CSV that is not a TRACKR session is reported and skipped; the other files are still imported.
- **Age from the app config:** the app's config now stores `birthday` instead of `age`. If `trackr_db.py` has not been updated to read `birthday`, it will not find an age in the config. In that case, set the profile with `python trackr_db.py athlete "NAME" --age N …`. The database itself (`athletes.age`, `profile_age`) still stores age.

### Reports

- **`list`:** date, duration, average and peak HR, TRIMP, calories, % time in each zone, HR recovery (valid tests only), gaps, and whether the session was corrected.
- **`weekly`:** sessions, minutes, TRIMP, calories, average and peak HR, and the share of easy (Z1–2) and hard (Z4–5) time (a common guideline is about 80% easy). It also shows the number of valid HR recovery tests (`HRR tests`), their average peak HR (`HRR peak`) and their average `HRR60`.
- **`hrr`:** every session's heart rate recovery: the peak HR, the HR 60 seconds later, the drop, whether it is a valid test, and if not, why. `--valid` lists only the valid tests, which is the trend to follow.
### Heart rate recovery (HRR60)

HRR60 is how many beats per minute your heart rate drops in the first minute after a hard effort. A faster drop generally means better fitness. As a rough guide from exercise-test research (with a slow walk as cool-down): under 12 bpm is low, 12–20 normal, 20–30 good, over 30 very good.

The drop depends heavily on how hard the effort was and what you did afterwards, so a session only counts as a **valid recovery test** when all of these hold:

1. **Hard peak:** the peak reaches Zone 4 (80% of heart rate reserve).
2. **Sustained effort:** the 2 minutes before the peak average Zone 3 or higher, so it was a real effort and not a spike.
3. **Real cool-down:** HR falls at least 5 bpm in the first 30 seconds and keeps falling to 60 seconds. If the second minute was recorded, HR is still falling then too, so easing back to a steady tempo does not count.
4. **No signal gap** between the peak and 60 seconds later.

Every hard effort in a session is checked, and the highest valid one is used, so a final effort with a cool-down counts even if your highest HR came earlier. When HR holds flat at the top of an effort, the drop is measured from the end of that plateau (within 2 bpm of the peak), where recovery starts. Sessions that are not valid tests still store their HRR60, with the reason in `hrr_note`, but are left out of the weekly HRR60.

**To record a valid test:** finish a session with 2–3 minutes of hard effort (Zone 4+), then walk slowly or stand for 1–2 minutes while still recording, with the strap snug. Do it the same way at least once a week. Compare HRR60 between tests with a similar peak HR: at the same peak, a rising HRR60 over weeks is a real sign of better recovery.

- **`fitness`:** the Banister fitness-fatigue model on daily TRIMP:
  - **CTL (fitness):** 42-day average.
  - **ATL (fatigue):** 7-day average.
  - **TSB (form):** CTL − ATL. Strongly negative means accumulated fatigue; slightly positive means fresh.

  CTL becomes meaningful after about 6 weeks of data.

### Database schema

| Table / view | Contents |
|---|---|
| `athletes` | `id`, `name` (unique, case-insensitive), `age`, `sex`, `weight_kg`, `rest_hr`, `max_hr` (NULL = estimated from age), `updated_at` |
| `sessions` | One row per session: `athlete_id`, `source_file`, `file_sha256`, `start_time`, `end_time`, `session_date`, `duration_s` (active time), `samples`, `avg_hr`, `max_hr_reached`, `min_hr`, `trimp`, `kcal`, `z1_s`…`z5_s` (seconds per zone), `peak_elapsed_s` (time of the peak used for HRR60), `hrr60_bpm` (HR drop 60 s after that peak, NULL if a gap or the session end prevents measuring), `hrr_peak_hr` (that peak HR), `hrr_valid` (1 = valid recovery test, 0 = not, NULL = no athlete profile), `hrr_note` (why it is not a valid test), `gaps`, `gap_s`, `avg_confidence`, `hr_source` (`app` or `strap`), `rr_status`, `rr_scale`, `corrected`, the profile used (`profile_rest_hr`, `profile_max_hr`, `profile_age`, `profile_weight`, `profile_sex`), `metrics_source` (`profile` or `csv`), `notes`, `imported_at` |
| `samples` | Every CSV row: `session_id`, `seq`, `time`, `elapsed_s`, `hr` (the heart rate all metrics use), `hr_filtered`, `hr_device`, `confidence`, `rmssd_ms` (NULL when not valid), `zone`, `rr_accepted_ms`, `rr_rejected`, `contact`, `rr_received_ms`. Deleted together with its session |
| `v_sessions` | Sessions with athlete name, minutes and zone percentages, ready for display |
| `v_weekly` | Weekly totals per athlete (`week` as `YYYY-Www`, numbered from the first Monday of the year, so one lower than the ISO week number in most calendars). `avg_hrr60`, `avg_hrr_peak` and `hrr_tests` use valid recovery tests only |

Times are local time in ISO 8601. The schema version is stored in `PRAGMA user_version` (currently 2), so a future tracking app can migrate the database safely. A database created with an earlier version is upgraded automatically the first time the new `trackr_db.py` opens it, and HRR60 is re-checked for every stored session. Nothing needs to be re-imported.

Example queries for a tracking app:

```sql
-- HR recovery trend (higher = better fitness)
SELECT session_date, hrr_peak_hr, hrr60_bpm FROM v_sessions
WHERE athlete = 'Theerawat Ramchuen' AND hrr_valid = 1 ORDER BY session_date;

-- Weekly training volume and easy / hard balance
SELECT week, minutes, easy_pct, hard_pct FROM v_weekly WHERE athlete = 'Theerawat Ramchuen';

-- Heart rate curve of one session (for a chart)
SELECT elapsed_s / 60.0 AS minute, hr, zone FROM samples WHERE session_id = 20 ORDER BY seq;
```

The database can also be opened with tools such as [DB Browser for SQLite](https://sqlitebrowser.org/), or from pandas with `pd.read_sql("SELECT * FROM v_sessions", sqlite3.connect("trackr.db"))`.

**Size:** about 0.5 MB per 50-minute session with samples (at two samples per second), so a year of training stays well under 100 MB. Use `--no-samples` to store summaries only (then `recalc` is not possible for those sessions).

---

## Architecture

Everything is in a single file, `trackr_hr.py`.

```
 TRACKR strap ──BLE──►  ble_source()  ┐
              ──ANT+─►  ant_source()  ├─► SensorWorker (background thread + asyncio)
 Simulator ──────────►  sim_source()  ┘            │  RawSample
                                                   ▼
                                              queue.Queue
                                                   │  polled every 150 ms
                                                   ▼
                    TrackrApp (Tkinter main thread)
                    ├── HeartRateDetector   → filtered HR, confidence, HRV
                    ├── TrainingAnalytics   → zones, TRIMP, calories, time in zone
                    ├── matplotlib chart    → redrawn once per second
                    ├── config              → ~/.trackr_hr/config.json (Save Config / startup)
                    └── session recorder    → CSV + report PNG on Stop
```

| Component | Role |
|---|---|
| `parse_ble_hr_measurement()` | Decodes the Bluetooth Heart Rate Measurement characteristic (0x2A37): heart rate, skin contact, energy expended and R-R intervals |
| `ble_scan()` / `ble_source()` | Bluetooth discovery and streaming with `bleak`, with automatic reconnect |
| `ant_source()` | ANT+ Heart Rate profile with `openant`; derives R-R intervals from beat timing |
| `sim_source()` | Simulated workout with artifacts, for testing |
| `SensorWorker` | Runs the selected source in a background thread so the window never freezes |
| `RRValidator` | Stage 0: R-R unit correction and beat-to-beat check |
| `HeartRateDetector` | The detection algorithm (stages 0–5) |
| `TrainingAnalytics` | Zones, TRIMP, calories, averages and time in zone |
| `parse_birthday()` / `age_on()` / `age_from_birthday()` | Parse a `YYYY-MM-DD` birthday and calculate the age in whole years; reject invalid dates or ages outside 10–100 |
| `load_config()` / `write_config()` | Read the saved config at startup (checks the birthday and shows a message for older age-based configs) and write it (atomically) on Save Config |
| `TrackrApp` | The Tkinter window, session state machine (ready → recording ⇄ paused → ready), chart, config and file saving |
| `TrackrApp._render_report()` | Draws the session report PNG |

**Bluetooth identifiers used:** Heart Rate Service `0x180D`, Heart Rate Measurement `0x2A37`, Battery Level `0x2A19`.

---

## Troubleshooting

| Problem | What to try |
|---|---|
| **"Waiting for the heart rate strap…" at startup** | The saved strap is not awake or is out of range. Put it on with moistened electrodes; the app connects by itself. To stop the app from connecting at startup, set `"auto_connect": false` in the config |
| **Sensor battery shows `--`** | The strap does not provide the standard Bluetooth Battery Service (or, on ANT+, has not sent a battery page yet). Heart rate is not affected |
| **Settings panel width is not kept** | Press **Save Config** after dragging the divider |
| **Scan finds no strap** | Moisten the electrodes and wear the strap; it sleeps when not on skin. Make sure Bluetooth is on, and close other apps connected to the strap (phone apps, watches), since most straps accept only one Bluetooth connection at a time |
| **"Bluetooth needs the bleak package"** | Run `pip install bleak` in the same Python environment you run the app from |
| **macOS: scan does nothing** | Allow Bluetooth access for your terminal or IDE in System Settings → Privacy & Security → Bluetooth |
| **Linux: Bluetooth errors** | Check `systemctl status bluetooth`; make sure your user can access BlueZ |
| **"ANT+ needs openant…"** | Run `pip install openant` and plug in the ANT+ stick |
| **ANT+ stick not found** | Windows: install the WinUSB driver with Zadig. Linux: add the udev rule from [Installation](#installation). Close Garmin Express or other software using the stick |
| **HRV shows `n/a`** | The strap does not send real beat-to-beat R-R data (status bar: *"This strap does not send beat-to-beat R-R data"*). Heart rate is still correct; it comes from the strap. HRV needs a strap that sends R-R per beat as the Bluetooth standard describes |
| **Status bar: "This strap sends R-R intervals in milliseconds…"** | Information only. The strap does not follow the Bluetooth unit standard, and the app has corrected it. No action needed |
| **Grey "no signal" band in the chart** | No data arrived for 10 seconds or more, usually a short Bluetooth dropout. Keep the computer within a few metres of the strap with a clear line of sight. The session continues automatically when data returns |
| **ANT+ shows HR but HRV stays `--`** | Some `openant` versions name the beat-timing fields differently, so R-R intervals are not received. Heart rate still works; only HRV and the beat-level algorithm stages are affected |
| **Signal is amber or red, or "No contact"** | Wet the electrodes, tighten the strap, and position it just below the chest muscles. Dry skin and loose straps are the most common cause of bad readings, especially in the first minutes |
| **Reading jumps at the start** | Normal for the first few seconds while the algorithm learns your rhythm |
| **"No signal" during a session** | The strap went out of range or lost contact. Bluetooth reconnects automatically; the session keeps running |
| **"Sensor stopped" message** | The connection ended with an error. Press **Stop** to save, then **Start** to reconnect |
| **No module named tkinter** | Linux: `sudo apt install python3-tk`. macOS with Homebrew: `brew install python-tk` |
| **Settings are not remembered** | Press **Save Config** after changing settings; changes are not saved automatically. Check the status bar at startup: it says whether the config was loaded |
| **"Saved config could not be read"** | The config file is damaged. Fix it in a text editor, or just press Save Config to write a new one |
| **Birthday shows `invalid date`** | Use the format `YYYY-MM-DD`, for example `1990-05-14`. The date must exist, and the age must be between 10 and 100 |
| **"Age is now taken from your birthday" at startup** | The config was saved by an earlier version that stored age. Enter your birthday and press **Save Config** |
| **`unrecognized arguments: --age`** | `--age` was replaced. Use `--birthday YYYY-MM-DD` |
| **Settings differ from what I saved** | A command-line option (for example `--minutes`) overrides the saved value for that run |
| **Name shows as boxes in the report** | The computer has no font for that script. Windows and macOS include Thai fonts; on Linux install one, for example `sudo apt install fonts-thai-tlwg` |
| **Text looks blurry on Windows** | The app turns on high-DPI support automatically; if it still looks blurry, check Windows display scaling settings |

---

## Limitations

- **Not a medical device.** The TRACKR training app is for sport and fitness. Do not use it to diagnose or monitor any medical condition. Consult a doctor before starting a new training programme, especially if you have a heart condition.
- Max HR from age (calculated from the birthday), calories and training load are **estimates**. Entering your measured max HR and resting HR improves the zones.
- The app connects to **one strap at a time**.
- Session files are saved only when you press **Stop** or choose to save when closing the window. If the app is force-quit, the session in progress is lost.
- The ANT+ beat-timing fields depend on the installed `openant` version (see [Troubleshooting](#troubleshooting)).

---

## Change log

### 2026-11-16: Birthday replaces age

- **Settings panel:** the **Age** spinbox is replaced by **Birthday (YYYY-MM-DD)**, and the calculated age is shown next to it.
- **Calculations:** max HR (Tanaka) and calories use the age calculated from the birthday on the current date.
- **Config file:** `"age"` is replaced by `"birthday"`. An older config shows a message asking for the birthday, and age 30 is used until it is entered.
- **Command line:** `--age N` is replaced by `--birthday YYYY-MM-DD`.
- **Session report (PNG):** the **AGE** card is replaced by **BIRTHDAY**.

# TRACKR HEART RATE – Training App

TRACKR HEART RATE is a desktop training app for the **TRACKR HEART RATE chest strap**. It connects to the strap over **Bluetooth LE** or **ANT+**. It also has a built-in **simulator** you can use for testing. While you train, it shows your live heart rate, training zones and training statistics. When a session ends, it saves the data as a CSV file and a PNG session report.

---

## Contents

1. [Features](#features)
2. [Requirements](#requirements)
3. [Installation](#installation)
4. [Quick start](#quick-start)
5. [Using the app](#using-the-app)
6. [Settings reference](#settings-reference)
7. [Command-line options](#command-line-options)
8. [Configuration file](#configuration-file)
9. [Session output](#session-output)
10. [Calculations](#calculations)
11. [Heart-rate detection algorithm](#heart-rate-detection-algorithm)
12. [Architecture](#architecture)
13. [Troubleshooting](#troubleshooting)
14. [Change log](#change-log)

---

## Features

- **Sensor sources:** Bluetooth LE (standard Heart Rate profile), ANT+ (needs a USB stick) and a built-in simulator.
- **Advanced beat detection:** the app checks the strap's R-R intervals, removes bad readings (artifacts) and repairs missed beats. It then combines its own result with the strap's heart rate and smooths it adaptively.
- **Real-time chart:** the heart-rate line is coloured by training zone. The display period is the same as the training time (default **50 min**).
- **Session controls:** Start, Pause, Resume and Stop. Press **Space** to pause or resume.
- **Live values:** heart rate, zone and % of max HR, elapsed and remaining time, sensor battery, average and peak HR, HRV (RMSSD), signal quality, training load (TRIMP), calories and time in zone.
- **Alerts:** a sound and a status message when your heart rate goes above the HR alert value, and when you reach the target training time.
- **Auto-connect:** at startup, the app connects to the saved Bluetooth strap and shows live HR and battery level before a session starts.
- **Birthday-based age:** you enter the athlete's birthday, and the app calculates the age from it every time.
- **Resizable settings panel:** the panel width is saved in the config file.
- **Save Config:** settings are saved and loaded automatically the next time the app starts.
- **Session output:** each session is saved as a CSV file and a PNG report in `./trackr_sessions`.
- **Non-Latin names:** names such as Thai names display correctly in charts and reports if a suitable font is installed.

---

## Requirements

| Item | Version / note |
|---|---|
| Python | 3.9 or newer, with Tkinter (Tkinter is included with the python.org installers) |
| `matplotlib`, `numpy` | Required |
| `bleak` | Optional – needed for Bluetooth LE |
| `openant` | Optional – needed for ANT+, plus an ANT+ USB stick |
| OS | Windows, macOS or Linux (HiDPI support is enabled automatically on Windows) |

> On Linux, if Tkinter is missing, install it with your package manager (for example `sudo apt install python3-tk`).

---

## Installation

```bash
pip install matplotlib numpy     # required
pip install bleak                # Bluetooth LE
pip install openant              # ANT+ (needs an ANT+ USB stick)
```

---

## Quick start

```bash
python trackr_hr.py                                     # open the app
python trackr_hr.py --source sim                        # start with the simulator selected
python trackr_hr.py --minutes 60 --birthday 1990-05-14 --rest-hr 55
python trackr_hr.py --config coach_athlete2.json        # use another config file
```

1. Choose a **Source**. For Bluetooth LE, press **Scan** and pick your strap.
2. Fill in the **Athlete** settings: name, birthday, resting HR, max HR, weight and sex.
3. Set the **Training time** and, if you want one, an **HR alert**.
4. Press **Save Config** so these settings load automatically next time.
5. Press **▶ Start**. Press **■ Stop** to finish. The session is then saved and a summary is shown.

---

## Using the app

### Window layout

- **Left panel – settings:** Sensor, Athlete and Session settings, the control buttons and **Save Config**. Drag the divider to resize the panel.
- **Header:** live heart rate, current zone and % of max HR, connection status, and a recording/paused badge with the elapsed time.
- **Value cards:** Sensor battery, Remaining, Avg HR, Peak HR, HRV (RMSSD), Signal, Training load and Calories. The cards move into fewer columns when the window is narrow.
- **Chart:** heart rate against training time, with the zone bands drawn in the background.
  - Pauses are shown as dotted lines.
  - Data gaps of **10 s or more** are shaded as "no signal".
- **Time-in-zone bar:** the share of time spent in each zone.

### Session controls

| Control | Action |
|---|---|
| ▶ Start | Checks the settings, locks the athlete/sensor settings, connects to the sensor and starts recording. |
| ❚❚ Pause | Stops the clock. The sensor stays connected, and paused time is not counted. |
| ▶ Resume | Continues recording. |
| ■ Stop | Asks for confirmation, then saves the CSV and PNG files and shows the training summary. |
| Space | Pauses or resumes (except when you are typing in a field). |

When the target training time is reached, the app beeps and the **Remaining** card turns green. It then counts the extra time as `+mm:ss`. Recording continues until you press Stop.

If you close the window during a session, the app asks whether to save the session first.

---

## Settings reference

### Sensor

| Setting | Description |
|---|---|
| Source | `Bluetooth LE`, `ANT+` or `Simulator` |
| BLE device | The strap to connect to. Press **Scan** to search for about 8 s. The search finds devices that offer the Heart Rate service or have "trackr" in their name. |
| ANT+ ID | The ANT+ device number from 0 to 65535. **0** connects to any strap. |

### Athlete

| Setting | Valid values | Notes |
|---|---|---|
| Name | Free text | Used in the reports and the file names. |
| **Birthday** | `YYYY-MM-DD`; must give an age of **10–100** | The calculated age is shown next to the field. If the field is blank, the app uses **age 30 (default)**. If the date is not valid, the field shows `invalid date`. |
| Resting HR | 30–120 bpm | Used for the zones and TRIMP. |
| Max HR | 120–230 bpm, or blank | If blank, it is estimated from the age with the Tanaka formula. |
| Weight | 30–250 kg | Used for the calorie estimate. |
| Sex | Male / Female | Used for TRIMP and the calorie estimate. |

### Session

| Setting | Valid values | Notes |
|---|---|---|
| Training time (min) | 1–600 (default 50) | Sets the target time and the length of the chart. |
| HR alert (bpm) | 60–250, or blank | If your HR reaches this value, the app beeps and shows a warning. It repeats at most every 5 s. |

---

## Command-line options

Command-line options override the saved config **for that run only**.

| Option | Description |
|---|---|
| `--config PATH` | Config file to load and save (default `~/.trackr_hr/config.json`) |
| `--name NAME` | Athlete name |
| `--source {ble,ant,sim}` | Sensor source |
| `--address ADDR` | BLE address or UUID of the strap (detected automatically if left out) |
| `--ant-id N` | ANT+ device ID (0 = any) |
| `--minutes M` | Training time and chart display period in minutes (default 50) |
| `--birthday YYYY-MM-DD` | Athlete birthday. The age is calculated from it, and an invalid date gives an error. |
| `--rest-hr N` | Resting HR |
| `--max-hr N` | Replaces the estimated max HR |
| `--weight KG` | Body weight in kg |
| `--sex {m,f}` | Sex |
| `--alert-hr N` | Alert when HR goes above this value |

---

## Configuration file

**Save Config** writes the settings to `~/.trackr_hr/config.json`, or to the file given with `--config`. The file is written to a temporary file first and then swapped in, so it is never left half-written. If the file is missing or can't be read, the app starts with the default settings.

```json
{
  "name": "Theerawat R.",
  "source": "ble",
  "device": "TRACKR HR 1234",
  "device_address": "AA:BB:CC:DD:EE:FF",
  "ant_id": 0,
  "birthday": "1990-05-14",
  "rest_hr": 55,
  "max_hr": null,
  "weight": 72.0,
  "sex": "m",
  "minutes": 50,
  "alert_hr": 175,
  "panel_width": 300,
  "auto_connect": true
}
```

| Key | Default | Description |
|---|---|---|
| `name` | `""` | Athlete name |
| `source` | `"ble"` | `ble`, `ant` or `sim` |
| `device` / `device_address` | `""` | Saved BLE strap (display name and address) |
| `ant_id` | `0` | ANT+ device ID |
| `birthday` | `""` | `YYYY-MM-DD`. A blank or invalid value means age 30 is used. |
| `rest_hr` | `60` | Resting HR (bpm) |
| `max_hr` | `null` | `null` means the Tanaka estimate is used |
| `weight` | `70.0` | kg |
| `sex` | `"m"` | `m` or `f` |
| `minutes` | `50` | Training time |
| `alert_hr` | `null` | HR alert (bpm) |
| `panel_width` | `300` | Settings panel width in pixels (260–600) |
| `auto_connect` | `true` | Connect to the saved BLE strap at startup |

> **Upgrading from an older version:** older config files stored `"age"`. The app now ignores that value. When it loads an old file, it asks you to enter the birthday and press **Save Config**. Until you do, it uses age 30.

---

## Session output

Sessions are saved in `./trackr_sessions/`, inside the folder you start the app from. If no heart-rate data was recorded, nothing is saved.

```
trackr_sessions/
├── session_20261116_070000_Theerawat_R.csv
└── session_20261116_070000_Theerawat_R.png
```

### CSV columns

| Column | Description |
|---|---|
| `time` | Time of the sample (ISO 8601, to the millisecond) |
| `elapsed_s` | Training time in seconds |
| `hr_filtered` | Heart rate after the app's filtering (bpm) |
| `hr_device` | Heart rate reported by the strap (bpm) |
| `confidence` | Signal confidence (0–1) |
| `rmssd_ms` | HRV (RMSSD) in ms |
| `zone` | Training zone (1–5) |
| `trimp` | Training load (TRIMP) so far |
| `kcal` | Calories so far |
| `rr_accepted_ms` | R-R intervals the app accepted (ms) |
| `rr_rejected` | Number of R-R intervals rejected |
| `contact` | Skin contact, if the strap reports it |
| `rr_received_ms` | R-R intervals as received, after unit correction |
| `rr_status` | `checking`, `ok`, `synthetic` or `no_rr` |
| `rr_scale` | R-R unit scale applied (1.0 or 1.024) |

### PNG session report

- **Title:** resting HR and max HR.
- **Athlete cards:** **NAME, BIRTHDAY, SEX, WEIGHT, DATE / TIME**.
- **Summary cards:** **DURATION, AVG HR, PEAK HR, LOAD (TRIMP), CALORIES**.
- **Heart-rate chart:** coloured by zone, with the peak marked. It also shows the target-time line, pauses and no-signal gaps.
- **Time-in-zone bar:** % and time per zone, with the bpm range of each zone.

---

## Calculations

### Age

```
age = today.year − birth.year − (1 if today's (month, day) < birthday's (month, day) else 0)
```

The age is calculated again each time the settings are applied, so it stays correct after a birthday. A birthday of 29 Feb is handled correctly.

### Max HR (if not entered)

```
Max HR = round(208 − 0.7 × age)        # Tanaka formula
```

### Training zones (Karvonen / heart-rate reserve)

`HRR fraction = (HR − Resting HR) / (Max HR − Resting HR)`

| Zone | Name | % HRR |
|---|---|---|
| 1 | Z1 Recovery | 50–60 % (below 50 % is shown as "Warm-up") |
| 2 | Z2 Endurance | 60–70 % |
| 3 | Z3 Tempo | 70–80 % |
| 4 | Z4 Threshold | 80–90 % |
| 5 | Z5 VO2max | 90–100 % |

### Training load – Banister TRIMP

```
TRIMP += (Δt / 60) × HRR × 0.64 × e^(b × HRR)     b = 1.92 (male), 1.67 (female)
```

Δt is the time step in seconds, capped at 5 s per sample. Paused time is not counted.

### Calories – Keytel et al. (2005)

```
Male:   kcal/min = (−55.0969 + 0.6309·HR + 0.1988·weight + 0.2017·age) / 4.184
Female: kcal/min = (−20.4022 + 0.4472·HR − 0.1263·weight + 0.074·age)  / 4.184
```

---

## Heart-rate detection algorithm

The app processes each sensor packet in these stages (`RRValidator` and `HeartRateDetector`):

| Stage | Name | What it does |
|---|---|---|
| 0 | R-R validation | Uses **30** packets to check the strap's R-R data. If the strap sends **milliseconds** instead of 1/1024 s, the app rescales the values (BLE only, 0.8 % tolerance). If most values repeat, the strap is not sending real beat-to-beat data. The app then uses the strap's own HR and hides HRV. The repeat check switches on at **50 %** repeats and off again at **30 %**. |
| 1 | Physiological gate | Drops R-R intervals outside **270–2000 ms** (30–220 bpm). |
| 2 | Adaptive median gate | Drops beats that differ by more than **20 %** from the median of the last 16 beats. The limit widens after repeated rejections, so a real fast change such as a sprint start is picked up again. |
| 3 | Missed-beat repair | Splits an interval about 2× or 3× the median into equal beats. Repaired beats are not used for HRV. |
| 4 | Sensor fusion | Combines the beat-based HR with the strap's HR. The weighting depends on a confidence score based on contact, rejection rate and R-R stability. |
| 5 | Adaptive smoothing | A Kalman-style filter. It reacts faster when HR changes quickly and smooths more when HR is steady or the signal is poor. |

**HRV** is shown as RMSSD, calculated from accepted beat-to-beat intervals only.

---

## Architecture

```
┌───────────────────────────┐   queue.Queue   ┌───────────────────────────────┐
│ SensorWorker (thread)     │ ─────────────▶  │ TrackrApp (Tkinter main loop) │
│  asyncio loop             │  ("sample",     │  _poll → _on_sample           │
│  ble_source / ant_source /│   RawSample)    │  HeartRateDetector            │
│  sim_source               │                 │  TrainingAnalytics            │
└───────────────────────────┘                 │  chart, cards, CSV/PNG output │
                                              └───────────────────────────────┘
```

| Component | Responsibility |
|---|---|
| `RawSample` | One sensor packet in a common format for BLE, ANT+ and the simulator (HR, R-R, contact, energy, battery). |
| `parse_ble_hr_measurement` | Decodes the Bluetooth Heart Rate Measurement characteristic (0x2A37). |
| `RRValidator` | Stage 0: checks R-R units and whether real beat-to-beat data is present. |
| `HeartRateDetector` | Stages 1–5, HRV and confidence. |
| `TrainingAnalytics` | Zones, max HR, TRIMP, calories, average/peak HR and time in zone. |
| `ble_scan`, `ble_source` | Bluetooth LE scan and connection with `bleak`. The battery level (0x2A19) is read every 60 s. |
| `ant_source` | ANT+ heart-rate connection with `openant`. |
| `sim_source` | Simulated workout in a 2-minute cycle (warm-up, intervals, cool-down), with artifacts added on purpose. |
| `SensorWorker` | Runs the selected source in a background asyncio thread. |
| `parse_birthday`, `age_on`, `age_from_birthday` | Birthday parsing and age calculation. |
| `load_config`, `write_config` | Loading, checking and saving the config file. |
| `TrackrApp` | The GUI, session state (idle, running, paused), alerts and file output. |

**Bluetooth identifiers:** Heart Rate service `0x180D`, HR Measurement `0x2A37`, Battery Level `0x2A19`.

---

## Troubleshooting

| Problem | Solution |
|---|---|
| "Bluetooth needs the bleak package" | `pip install bleak` |
| ANT+ does not connect | `pip install openant`, plug in the ANT+ USB stick and set the ANT+ ID (or 0 for any strap). |
| Strap not found in Scan | Wet the strap's electrodes, put it on, and make sure it is not connected to another app or phone. |
| "● No signal" | No data received for more than 6 s. Check that the strap fits well and is in range. |
| Signal shows "No contact" | The strap reports no skin contact. Wet the electrodes and tighten the strap. |
| HRV is not shown | The strap does not send real beat-to-beat R-R data. HR still works, using the strap's own value. |
| Birthday shows `invalid date` | Use the `YYYY-MM-DD` format (e.g. `1990-05-14`). The age must be between 10 and 100. |
| Message asks for a birthday at startup | The config file comes from an older version that used age. Enter the birthday and press **Save Config**. |
| Report PNG not created | The CSV is still saved, and a warning explains the cause. |
| `ModuleNotFoundError: _tkinter` | Install Tkinter for your Python (e.g. `python3-tk` on Linux). |

---

## Change log

### 2026-11-16 – Birthday replaces age

- In the settings panel, the **Age** field is replaced by **Birthday (YYYY-MM-DD)**, and the calculated age is shown next to it.
- The age used for max HR and calories is now calculated from the birthday each time.
- In the config file, `"age"` is replaced by `"birthday"`. Old config files ask you to enter a birthday.
- On the command line, `--age` is replaced by `--birthday YYYY-MM-DD`.
- In the PNG report, the **AGE** card is replaced by **BIRTHDAY** (e.g. "14 May 1990").

#!/usr/bin/env python3
"""
TRACKR SLEEP - Sleep Monitor & Sleep Quality Analysis (GUI)
===========================================================

Companion to trackr_hr.py. It re-uses the same sensor layer (Bluetooth LE,
ANT+ or simulator) and the same beat-detection algorithm, and adds overnight
sleep tracking with analysis and long-term quality tracking.

* Press "Start Sleep" at bedtime, "Wake up" in the morning
* Heart rate + HRV (RMSSD) are recorded in 30-second epochs all night
* Sleep stages (Awake / REM / Light / Deep) are estimated from HR and HRV
* Night analysis: time asleep, efficiency, latency, awakenings, stage %,
  sleeping HR, HRV, HR dip, and a 0-100 Sleep Score with plain-language insights
* History tab: every night is kept; trends (score, duration, stages, HR/HRV,
  bed/wake regularity), 7-night averages, sleep debt and consistency
* Every night is saved as JSON + CSV + a report PNG in ./trackr_sleep

How the stages are estimated (important)
----------------------------------------
A chest strap measures the heart, not movement. Stages are therefore an
ESTIMATE from physiology, scored relative to YOUR OWN night (percentiles):
  Deep   - lowest, steadiest heart rate with high HRV
  REM    - higher and more variable heart rate with low HRV
  Light  - everything in between
  Awake  - heart rate surging above the night's sleeping floor
Smoothing and sleep-cycle priors (e.g. no REM in the first 45 min after sleep
onset) are then applied. This is not a medical device or a sleep study.

Install
-------
    pip install matplotlib numpy bleak openant   # same as trackr_hr.py
    (trackr_hr.py must be in the same folder as this file)

Run
---
    python trackr_sleep.py                          # open the app
    python trackr_sleep.py --source sim             # simulated night (fast-forward)
    python trackr_sleep.py --target-hours 8 --age 35 --rest-hr 55
    python trackr_sleep.py --demo-history 14        # create 14 synthetic nights to try the trends
    python trackr_sleep.py --history                # print trend analysis, no window
    python trackr_sleep.py --data-dir my_sleep      # keep nights in another folder
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import csv
import faulthandler
import glob
import json
import logging
import math
import os
import queue
import random
import statistics
import subprocess
import sys
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterator, List, Optional, Tuple

try:
    from trackr_hr import (ACCENT, BG, FG, FONT, MUTED, PANEL, PANEL2, SOURCES, HeartRateDetector,
                           RawSample, SensorWorker, ble_scan, fmt_time, safe_filename, write_config)
except ImportError as exc:                                    # pragma: no cover
    sys.exit(f"trackr_sleep.py needs trackr_hr.py in the same folder ({exc}).")

import tkinter as tk
from tkinter import messagebox, ttk

import numpy as np
from matplotlib import dates as mdates
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure
from matplotlib.patches import FancyBboxPatch

# ==========================================================================
# Constants
# ==========================================================================
EPOCH_S = 30                      # analysis window
SIM_STEP_S = 5                    # simulator packet spacing (virtual seconds)
MIN_SESSION_MIN = 15              # shorter sessions ask before saving
SLEEP_STAGES = ("Light", "Deep", "REM")
STAGE_HEX = {"Awake": "#f59e0b", "REM": "#c084fc", "Light": "#38bdf8", "Deep": "#2563eb"}
STAGE_Y = {"Awake": 3, "REM": 2, "Light": 1, "Deep": 0}
QUALITY_HEX = {"Excellent": "#22c55e", "Good": "#84cc16", "Fair": "#f59e0b",
               "Poor": "#ef4444", "No sleep": MUTED}
SLEEP_DIR = "trackr_sleep"
JOURNAL_NAME = "_inprogress.jsonl"          # crash-safe record of the night in progress
log = logging.getLogger("trackr_sleep")
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".trackr_sleep", "config.json")
DEFAULT_CONFIG = {
    "name": "", "source": "ble", "device": "", "device_address": "", "ant_id": 0,
    "age": 30, "rest_hr": 60, "target_hours": 8.0, "sim_speed": 120,
    "panel_width": 300, "auto_connect": True, "data_dir": SLEEP_DIR,
}


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def hm(minutes: float) -> str:
    m = int(round(minutes))
    return f"{m // 60}h {m % 60:02d}m"


def clock(ts: Optional[float]) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M") if ts else "—"


# ==========================================================================
# 1. Epoch building (30 s windows of filtered HR + HRV)
# ==========================================================================
@dataclass
class Epoch:
    idx: int
    hr: Optional[float] = None        # mean filtered HR in the epoch
    hr_sd: Optional[float] = None     # HR variability inside the epoch (movement / arousal)
    rmssd: Optional[float] = None     # HRV from accepted R-R intervals
    stage: str = "Gap"                # Awake | REM | Light | Deep | Gap (no data)


def rmssd_of(rr: List[float]) -> Optional[float]:
    diffs = [b - a for a, b in zip(rr, rr[1:]) if abs(b - a) <= 0.25 * a]
    if len(diffs) < 10:
        return None
    return math.sqrt(sum(d * d for d in diffs) / len(diffs))


class EpochBuilder:
    def __init__(self, t0: float):
        self.t0 = t0
        self.epochs: List[Epoch] = []
        self.cur = 0
        self._clear()

    def _clear(self) -> None:
        self.hrs: List[float] = []
        self.rr: List[float] = []

    def _close(self) -> None:
        e = Epoch(self.cur)
        if len(self.hrs) >= 2:
            e.hr = float(np.mean(self.hrs))
            e.hr_sd = float(np.std(self.hrs))
            e.rmssd = rmssd_of(self.rr)
        self.epochs.append(e)
        self.cur += 1
        self._clear()

    def add(self, ts: float, hr: float, accepted: List[float], contact: Optional[bool]) -> int:
        """Add one filtered sample. Returns how many epochs were closed."""
        idx = max(self.cur, int((ts - self.t0) // EPOCH_S))
        closed = 0
        while self.cur < idx:
            self._close()
            closed += 1
        if hr > 0 and contact is not False:
            self.hrs.append(hr)
            self.rr.extend(accepted)
        return closed

    def flush(self) -> None:
        if self.hrs or self.rr:
            self._close()


# ==========================================================================
# 2. Sleep staging
# ==========================================================================
def _mode_filter(labels: List[str], w: int = 5) -> List[str]:
    half, out = w // 2, list(labels)
    for i, lab in enumerate(labels):
        if lab == "Gap":
            continue
        win = [x for x in labels[max(0, i - half): i + half + 1] if x != "Gap"]
        counts = Counter(win)
        best = max(counts.values())
        if counts[lab] != best:
            out[i] = next(s for s, c in counts.items() if c == best)
    return out


def _merge_short_runs(sm: List[str], lo: int, hi: int, min_len: int = 6) -> None:
    """Sleep-stage runs shorter than min_len epochs (3 min) are absorbed by their longest sleep neighbour."""
    while True:
        runs, i = [], lo
        while i < hi:
            j = i
            while j < hi and sm[j] == sm[i]:
                j += 1
            runs.append((i, j, sm[i]))
            i = j
        for k, (a, b, st) in enumerate(runs):
            if st in ("Awake", "Gap") or b - a >= min_len:
                continue
            cands = [r for r in (runs[k - 1] if k else None, runs[k + 1] if k + 1 < len(runs) else None)
                     if r and r[2] not in ("Awake", "Gap")]
            if cands:
                sm[a:b] = [max(cands, key=lambda r: r[1] - r[0])[2]] * (b - a)
                break
        else:
            return


def classify_night(epochs: List[Epoch], rest_hr: float) -> Tuple[Optional[int], Optional[int]]:
    """Assign a stage to every epoch (in place). Returns (onset_idx, wake_idx) or (None, None)."""
    for e in epochs:
        e.stage = "Gap" if e.hr is None else "Light"
    valid = [e for e in epochs if e.hr is not None]
    if len(valid) < 20:                                        # need >= 10 min of data
        return None, None

    hrs = np.array([e.hr for e in valid])
    sds = np.array([e.hr_sd for e in valid])
    rms = np.array([e.rmssd for e in valid if e.rmssd is not None])
    base = float(np.percentile(hrs, 15))                       # this night's sleeping floor
    p20, p30, p45 = (float(np.percentile(hrs, p)) for p in (20, 30, 45))
    med_sd = float(np.median(sds))
    med_rm = float(np.median(rms)) if len(rms) >= 10 else None
    awake_thr = max(base + 6.0, min(base + 10.0, rest_hr + 5.0))

    raw: List[str] = []
    recent: deque = deque(maxlen=20)
    for e in epochs:
        if e.hr is None:
            raw.append("Gap")
            continue
        local = statistics.median(recent) if len(recent) >= 5 else base
        rm_known = e.rmssd is not None and med_rm is not None
        if e.hr >= awake_thr or e.hr - local >= 8.0 or e.hr_sd >= max(4.0, 3.0 * med_sd):
            st = "Awake"
        elif e.hr <= p30 and e.hr_sd <= 1.1 * med_sd and (not rm_known or e.rmssd >= med_rm):
            st = "Deep"
        elif e.hr >= p45 and e.hr_sd >= med_sd and (not rm_known or e.rmssd < med_rm):
            st = "REM"
        else:
            st = "Light"
        raw.append(st)
        recent.append(e.hr)

    sm = _mode_filter(raw, 5)
    n = len(sm)
    sleepy = [1 if s in SLEEP_STAGES else 0 for s in sm]
    csum = np.concatenate([[0], np.cumsum(sleepy)])
    W = 20                                                     # 10 min persistent sleep
    onset = wake = None
    for i in range(0, n - W + 1):
        if sleepy[i] and csum[i + W] - csum[i] >= 18:
            onset = i
            break
    for j in range(n, W - 1, -1):
        if sleepy[j - 1] and csum[j] - csum[j - W] >= 18:
            wake = j
            break
    if onset is None or wake is None or wake - onset < W:
        for e, s in zip(epochs, sm):
            e.stage = "Gap" if s == "Gap" else "Awake"
        return None, None

    for i in range(n):                                         # before onset / after final wake
        if sm[i] != "Gap" and (i < onset or i >= wake):
            sm[i] = "Awake"
    i = onset                                                  # wake bouts < 2 min are micro-arousals
    while i < wake:
        if sm[i] == "Awake":
            j = i
            while j < wake and sm[j] == "Awake":
                j += 1
            if j - i < 4:
                sm[i:j] = ["Light"] * (j - i)
            i = j
        else:
            i += 1
    _merge_short_runs(sm, onset, wake)
    length = wake - onset
    for i in range(onset, wake):                               # sleep-cycle priors
        if sm[i] == "REM" and i < onset + 90:                  # no REM in first 45 min
            sm[i] = "Light"
        elif sm[i] == "Deep" and i >= onset + 0.65 * length and epochs[i].hr > p20:
            sm[i] = "Light"                                    # deep sleep is front-loaded
    _merge_short_runs(sm, onset, wake)
    for e, s in zip(epochs, sm):
        e.stage = s
    return onset, wake


# ==========================================================================
# 3. Night metrics, Sleep Score and insights
# ==========================================================================
def sleep_score(tst, eff, deep_pct, rem_pct, latency, awakenings, waso, target_min,
                stages_reliable: bool = True) -> dict:
    ratio = tst / target_min if target_min else 0
    if ratio < 1:
        dur = 35 * clamp((ratio - 0.4) / 0.6, 0, 1)
    else:
        dur = 35 * (1 if ratio <= 1.2 else max(0.7, 1 - (ratio - 1.2)))
    comp = {
        "Duration": (dur, 35),
        "Efficiency": (20 * clamp((eff - 65) / 25, 0, 1), 20),
        "Deep sleep": (15 * clamp(deep_pct / 13, 0, 1), 15),
        "REM sleep": (15 * clamp(rem_pct / 20, 0, 1), 15),
        "Falling asleep": (5 * clamp((45 - latency) / 30, 0, 1), 5),
        "Continuity": (clamp(10 - 2 * max(0, awakenings - 1) - max(0, waso - 20) / 10, 0, 10), 10),
    }
    if not stages_reliable:                    # HR-only night: Deep/REM are too uncertain to score
        comp.pop("Deep sleep")
        comp.pop("REM sleep")
    total = int(round(100.0 * sum(v for v, _ in comp.values()) / sum(mx for _, mx in comp.values())))
    return {"score": total, "components": {k: [round(v, 1), m] for k, (v, m) in comp.items()}}


def quality_label(score: int) -> str:
    return "Excellent" if score >= 85 else "Good" if score >= 70 else "Fair" if score >= 55 else "Poor"


def summarize(epochs: List[Epoch], rest_hr: float, target_h: float, start_ts: float,
              onset: Optional[int], wake: Optional[int]) -> dict:
    n, half = len(epochs), EPOCH_S / 60.0
    valid = sum(1 for e in epochs if e.hr is not None)
    m = {
        "start_ts": start_ts, "end_ts": start_ts + n * EPOCH_S, "time_in_bed_min": n * half,
        "data_quality_pct": round(100.0 * valid / n, 1) if n else 0.0,
        "target_hours": target_h, "rest_hr": rest_hr, "slept": onset is not None,
        "onset_ts": None, "wake_ts": None, "tst_min": 0.0, "efficiency_pct": 0.0,
        "latency_min": 0.0, "waso_min": 0.0, "awakenings": 0, "gap_min": 0.0,
        "deep_min": 0.0, "rem_min": 0.0, "light_min": 0.0,
        "deep_pct": 0.0, "rem_pct": 0.0, "light_pct": 0.0,
        "avg_hr": None, "min_hr": None, "hr_dip_pct": None, "avg_rmssd": None,
        "score": 0, "quality": "No sleep", "components": {},
    }
    if onset is None or wake is None:
        return m
    within = epochs[onset:wake]
    sleep_eps = [e for e in within if e.stage in SLEEP_STAGES]
    cnt = Counter(e.stage for e in within)
    tst = len(sleep_eps) * half
    waso = cnt["Awake"] * half
    awakenings = sum(1 for i, e in enumerate(within)
                     if e.stage == "Awake" and (i == 0 or within[i - 1].stage != "Awake"))
    pct = lambda mins: round(100.0 * mins / tst, 1) if tst else 0.0
    deep, rem, light = cnt["Deep"] * half, cnt["REM"] * half, cnt["Light"] * half
    hr_seq = [e.hr for e in sleep_eps if e.hr is not None]
    rm_seq = [e.rmssd for e in sleep_eps if e.rmssd is not None]
    avg_hr = float(np.mean(hr_seq)) if hr_seq else None
    if hr_seq:
        k = min(10, len(hr_seq))                               # lowest 5-minute average
        min_hr = float(np.min(np.convolve(hr_seq, np.ones(k) / k, mode="valid")))
    else:
        min_hr = None
    eff = 100.0 * tst / m["time_in_bed_min"] if m["time_in_bed_min"] else 0.0
    latency = onset * half
    sc = sleep_score(tst, eff, pct(deep), pct(rem), latency, awakenings, waso, target_h * 60,
                     stages_reliable=bool(rm_seq))
    m.update({
        "onset_ts": start_ts + onset * EPOCH_S, "wake_ts": start_ts + wake * EPOCH_S,
        "tst_min": tst, "efficiency_pct": round(eff, 1), "latency_min": latency,
        "waso_min": waso, "awakenings": awakenings, "gap_min": cnt["Gap"] * half,
        "deep_min": deep, "rem_min": rem, "light_min": light,
        "deep_pct": pct(deep), "rem_pct": pct(rem), "light_pct": pct(light),
        "avg_hr": avg_hr, "min_hr": min_hr,
        "hr_dip_pct": round(100.0 * (rest_hr - avg_hr) / rest_hr, 1) if avg_hr and rest_hr else None,
        "avg_rmssd": float(np.mean(rm_seq)) if rm_seq else None,
        "score": sc["score"], "quality": quality_label(sc["score"]), "components": sc["components"],
    })
    return m


def night_insights(m: dict, previous: Optional[List[dict]] = None) -> List[str]:
    """Plain-language findings for one night (previous = earlier nights, for personal baselines)."""
    if not m["slept"]:
        return ["No sustained sleep was detected. Make sure the strap stayed on with good skin "
                "contact and that the recording lasted at least 30 minutes."]
    out: List[str] = []
    target = m["target_hours"] * 60
    diff = m["tst_min"] - target
    if diff < -30:
        out.append(f"You slept {hm(m['tst_min'])}, {hm(-diff)} short of your {m['target_hours']:g} h target. "
                   "Moving bedtime earlier is usually the biggest single improvement.")
    elif diff > 90:
        out.append(f"You slept {hm(m['tst_min'])}, well above your target. Regularly sleeping much longer "
                   "than needed can mean you are paying back sleep debt or are under strain.")
    else:
        out.append(f"Sleep duration of {hm(m['tst_min'])} is close to your {m['target_hours']:g} h target.")
    if m["latency_min"] > 30:
        out.append(f"It took about {m['latency_min']:.0f} min to fall asleep. A consistent wind-down routine, "
                   "no screens or caffeine late in the day and a cooler room often help.")
    if m["efficiency_pct"] < 85:
        out.append(f"Sleep efficiency was {m['efficiency_pct']:.0f}% (85%+ is considered good): "
                   f"{m['waso_min']:.0f} min awake after falling asleep"
                   f" in {m['awakenings']} awakening(s).")
    hrv_ok = m["avg_rmssd"] is not None
    if not hrv_ok:
        out.append("No HRV (beat-to-beat R-R) data was received, so stages were estimated from heart rate "
                   "alone. Sleep timing, awakenings and HR are reliable; Deep/REM are rough and are left out "
                   "of the score. Check the strap's R-R setting or try another strap/connection.")
    if hrv_ok and m["deep_pct"] < 10:
        out.append(f"Deep sleep was low ({m['deep_pct']:.0f}% of the night; typical 13-23%). Alcohol, "
                   "late heavy meals, a warm room or hard training late in the evening can reduce it.")
    elif hrv_ok and m["deep_pct"] > 23:
        out.append(f"Deep sleep was high ({m['deep_pct']:.0f}%), common after hard training or short sleep.")
    if hrv_ok and m["rem_pct"] < 15:
        out.append(f"REM sleep was low ({m['rem_pct']:.0f}%; typical 20-25%). It is concentrated in the "
                   "last hours of the night, so cutting the night short removes it first.")
    if m["hr_dip_pct"] is not None:
        if m["hr_dip_pct"] < 10:
            dip = (f"only {m['hr_dip_pct']:.0f}% below" if m["hr_dip_pct"] > 0 else "not below")
            out.append(f"Sleeping heart rate was {dip} your resting HR "
                       "(a 10-20% dip is typical). A small dip can follow stress, illness, alcohol or late exercise.")
        else:
            out.append(f"Healthy overnight heart rate dip of {m['hr_dip_pct']:.0f}% "
                       f"(average {m['avg_hr']:.0f}, lowest {m['min_hr']:.0f} bpm).")
    base = [p["avg_rmssd"] for p in (previous or [])[-14:] if p.get("avg_rmssd")]
    if m["avg_rmssd"] and len(base) >= 3:
        ref = float(np.mean(base))
        chg = 100.0 * (m["avg_rmssd"] - ref) / ref
        if chg <= -15:
            out.append(f"Overnight HRV ({m['avg_rmssd']:.0f} ms) is {abs(chg):.0f}% below your recent average "
                       f"({ref:.0f} ms): recovery looks incomplete, so consider an easier day.")
        elif chg >= 15:
            out.append(f"Overnight HRV ({m['avg_rmssd']:.0f} ms) is {chg:.0f}% above your recent average: "
                       "good recovery.")
    if m["data_quality_pct"] < 85:
        out.append(f"Only {m['data_quality_pct']:.0f}% of the night had valid heart rate data, so the "
                   "estimates are less reliable. Moisten the electrodes and check strap fit.")
    return out


def format_night_text(m: dict, insights: List[str]) -> str:
    if not m["slept"]:
        return "\n".join(insights)
    comp = "   ".join(f"{k} {v:.0f}/{mx}" for k, (v, mx) in m["components"].items())
    return (f"SLEEP SCORE  {m['score']}/100  ({m['quality']})\n{comp}\n\n"
            f"Asleep {clock(m['onset_ts'])} → awake {clock(m['wake_ts'])}   |   in bed {hm(m['time_in_bed_min'])}   |   "
            f"asleep {hm(m['tst_min'])}\n"
            f"Efficiency {m['efficiency_pct']:.0f}%   Latency {m['latency_min']:.0f} min   "
            f"Awake after onset {m['waso_min']:.0f} min ({m['awakenings']}×)\n"
            f"Deep {m['deep_pct']:.0f}%   REM {m['rem_pct']:.0f}%   Light {m['light_pct']:.0f}%\n\n"
            + "\n".join("• " + s for s in insights))


# ==========================================================================
# 4. Night recorder (no GUI - used by the app, the demo and the tests)
# ==========================================================================
class Journal:
    """Append-only, crash-safe record of the night in progress: one flushed + fsync'd line per epoch.
    If the app, the terminal or Windows dies, at most the last 30 seconds are lost."""

    def __init__(self, path: str):
        self.path = path
        self.fh = None
        self.failed = False

    def begin(self, meta: dict) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        self.fh = open(self.path, "w", encoding="utf-8")
        self._write({"type": "meta", **meta})

    def resume(self) -> None:
        self.fh = open(self.path, "a", encoding="utf-8")

    def _write(self, obj: dict) -> None:
        if self.fh is None or self.failed:
            return
        try:
            self.fh.write(json.dumps(obj, separators=(",", ":")) + "\n")
            self.fh.flush()
            os.fsync(self.fh.fileno())
        except (OSError, ValueError) as exc:
            self.failed = True
            log.error("Journal write failed: %s", exc)

    def add_epoch(self, e: "Epoch") -> None:
        r = lambda v, n: None if v is None else round(v, n)
        self._write({"type": "e", "i": e.idx, "hr": r(e.hr, 2), "sd": r(e.hr_sd, 2), "rm": r(e.rmssd, 1)})

    def close(self) -> None:
        if self.fh:
            try:
                self.fh.close()
            except OSError:
                pass
            self.fh = None

    def delete(self) -> None:
        self.close()
        try:
            os.remove(self.path)
        except OSError:
            pass


class NightRecorder:
    def __init__(self, rest_hr: float, target_h: float, journal: Optional[Journal] = None,
                 athlete: Optional[dict] = None):
        self.rest_hr, self.target_h = rest_hr, target_h
        self.journal, self.athlete = journal, athlete or {}
        self.builder: Optional[EpochBuilder] = None
        self.t0: Optional[float] = None
        self.last_ts = 0.0
        self.onset: Optional[int] = None
        self.wake: Optional[int] = None
        self.dirty = False
        self.metrics: Optional[dict] = None

    @property
    def epochs(self) -> List[Epoch]:
        return self.builder.epochs if self.builder else []

    @property
    def elapsed(self) -> float:
        return (self.last_ts - self.t0) if self.t0 is not None else 0.0

    def add(self, raw: RawSample, hr: float, accepted: List[float]) -> int:
        if self.builder is None:
            self.t0 = raw.timestamp
            self.builder = EpochBuilder(self.t0)
            if self.journal is not None and self.journal.fh is None:
                self.journal.begin({"start_ts": self.t0, "started_wall": time.time(), "rest_hr": self.rest_hr,
                                    "target_h": self.target_h, "athlete": self.athlete})
        self.last_ts = raw.timestamp
        closed = self.builder.add(raw.timestamp, hr, accepted, raw.contact)
        if closed:
            if self.journal is not None:
                for e in self.epochs[-closed:]:
                    self.journal.add_epoch(e)
            self.onset, self.wake = classify_night(self.epochs, self.rest_hr)
            self.dirty = True
        return closed

    def live_stage(self) -> str:
        valid = sum(1 for e in self.epochs if e.hr is not None)
        if valid < 20:
            return "Calibrating…"
        return self.epochs[-1].stage

    def asleep_min(self) -> float:
        return sum(1 for e in self.epochs if e.stage in SLEEP_STAGES) * EPOCH_S / 60.0

    def finish(self) -> dict:
        if self.builder:
            before = len(self.epochs)
            self.builder.flush()
            if self.journal is not None:
                for e in self.epochs[before:]:
                    self.journal.add_epoch(e)
        self.onset, self.wake = classify_night(self.epochs, self.rest_hr)
        self.metrics = summarize(self.epochs, self.rest_hr, self.target_h, self.t0 or time.time(),
                                 self.onset, self.wake)
        return self.metrics


def read_journal(path: str) -> Optional[Tuple[dict, List[Epoch]]]:
    """Rebuild an interrupted night from its journal (a half-written last line is ignored)."""
    meta, rows = None, {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if o.get("type") == "meta" and meta is None:
                    meta = o
                elif o.get("type") == "e":
                    rows[int(o["i"])] = o
    except (OSError, KeyError, TypeError, ValueError):
        return None
    if meta is None or not rows or "start_ts" not in meta:
        return None
    eps = []
    for i in range(max(rows) + 1):
        o = rows.get(i)
        eps.append(Epoch(i, o.get("hr"), o.get("sd"), o.get("rm")) if o else Epoch(i))
    return meta, eps


def recorder_from_journal(meta: dict, eps: List[Epoch], journal: Journal) -> NightRecorder:
    rec = NightRecorder(meta.get("rest_hr", 60), meta.get("target_h", 8.0), journal, meta.get("athlete"))
    rec.t0 = meta["start_ts"]
    rec.builder = EpochBuilder(rec.t0)
    rec.builder.epochs, rec.builder.cur = eps, len(eps)
    rec.last_ts = rec.t0 + len(eps) * EPOCH_S
    rec.onset, rec.wake = classify_night(eps, rec.rest_hr)
    rec.dirty = True
    return rec


def finalize_night(rec: NightRecorder, data_dir: str, athlete: dict, stamp: datetime):
    """Analyse + save a night. The journal is deleted only after the files are safely written.
    Returns (metrics, insights, base_path, report_warning); raises OSError if the save fails."""
    m = rec.finish()
    previous = [n["metrics"] for n in load_nights(data_dir) if n["metrics"].get("slept")]
    insights = night_insights(m, previous)
    base = persist_night(data_dir, rec, athlete, stamp)
    warn = None
    try:
        render_report(base + ".png", rec.epochs, m, athlete, insights)
    except Exception as exc:
        warn = str(exc)
    if rec.journal is not None:
        rec.journal.delete()
    log.info("Night saved: %s (score %s, %s)", base, m["score"], m["quality"])
    return m, insights, base, warn


def keep_awake(on: bool) -> None:
    """Windows: stop the PC from going to sleep while a night is being recorded."""
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED if on else ES_CONTINUOUS)
    except Exception as exc:
        log.warning("keep_awake failed: %s", exc)


def record_samples(samples: Iterator[RawSample], rest_hr: float, target_h: float) -> NightRecorder:
    det, rec = HeartRateDetector(), NightRecorder(rest_hr, target_h)
    for raw in samples:
        hr, _conf, acc, _rej = det.process(raw)
        rec.add(raw, hr, acc)
    rec.finish()
    return rec


# ==========================================================================
# 5. Simulator (a realistic night with sleep cycles, awakenings, artifacts)
# ==========================================================================
# stage -> (HR offset above the sleeping floor, HR wander, RMSSD ms)
SIM_PROFILE = {"Awake": (14.0, 1.2, 25.0), "Light": (3.0, 0.15, 45.0),
               "Deep": (0.0, 0.10, 65.0), "REM": (5.0, 0.60, 28.0)}


def make_plan(rng: random.Random, quality: float) -> List[str]:
    """One stage per 30-s epoch: latency, 90-min cycles, awakenings, final wake."""
    plan = ["Awake"] * int((rng.uniform(5, 15) + (1 - quality) * 30) * 2)
    asleep_target = (4.2 + 4.0 * quality) * 120               # epochs of sleep
    asleep, k = 0, 0
    while asleep < asleep_target:
        cyc = int(rng.uniform(80, 100) * 2)
        deep = int(cyc * max(0.04, 0.30 - 0.07 * k) * (0.5 + 0.7 * quality))
        rem = int(cyc * min(0.38, 0.10 + 0.08 * k))
        light = max(0, cyc - deep - rem)
        seg = (["Light"] * int(light * 0.35) + ["Deep"] * deep + ["Light"] * int(light * 0.65)
               + ["REM"] * rem)
        plan += seg
        asleep += len(seg)
        k += 1
    for _ in range(int((1 - quality) * 9 + rng.random() * 2)):     # awakenings
        i, d = rng.randint(len(plan) // 6, len(plan) - 25), rng.randint(6, 20)
        plan[i:i + d] = ["Awake"] * d
    return plan + ["Awake"] * rng.randint(10, 30)


def simulate_night(seed=None, quality: float = 0.7, start_ts: Optional[float] = None) -> Iterator[RawSample]:
    rng = random.Random(seed)
    plan = make_plan(rng, quality)
    base = rng.uniform(47, 57)
    if start_ts is None:                                       # tonight / last night at 23:00
        t = datetime.now().replace(hour=23, minute=0, second=0, microsecond=0)
        if t > datetime.now():
            t -= timedelta(days=1)
        start_ts = t.timestamp()
    ts, hr_now, wander, rr_acc = start_ts, base + 14.0, 0.0, 0.0
    for stage in plan:
        off, wsd, rms = SIM_PROFILE[stage]
        for _ in range(EPOCH_S // SIM_STEP_S):
            hr_now += (base + off - hr_now) * (SIM_STEP_S / 90.0)
            wander = 0.9 * wander + rng.gauss(0, wsd)
            cur = hr_now + wander
            rr_list: List[float] = []
            while rr_acc < SIM_STEP_S * 1000:
                rr = 60000.0 / cur + rng.gauss(0, rms / 1.414)
                if rng.random() < 0.003:
                    rr *= 0.55                                 # ectopic / noise spike
                rr_list.append(rr)
                rr_acc += rr
            rr_acc -= SIM_STEP_S * 1000
            yield RawSample(ts, int(round(cur + rng.gauss(0, 1))), rr_list, True, None, "SIM", 80)
            ts += SIM_STEP_S


async def sleep_sim_source(log, speed: float):
    log(f"Simulator connected: one night is fast-forwarded at {speed:g}x. "
        "Press 'Wake up' when the night is over.")
    for raw in simulate_night(quality=random.uniform(0.4, 0.95)):
        yield raw
        await asyncio.sleep(SIM_STEP_S / max(1.0, speed))
    log("Simulated night finished. Press 'Wake up' to see the analysis.")
    while True:
        await asyncio.sleep(3600)


class SleepWorker(SensorWorker):
    """SensorWorker with a sleep simulator instead of the workout simulator."""

    def __init__(self, source, address, ant_id, out, sim_speed: float = 120.0):
        super().__init__(source, address, ant_id, out)
        self.sim_speed = sim_speed

    async def _main(self) -> None:
        if self.source != "sim":
            return await super()._main()
        gen = sleep_sim_source(self._log, self.sim_speed)
        try:
            async for raw in gen:
                self.out.put(("sample", raw))
        finally:
            await gen.aclose()


# ==========================================================================
# 6. Storage + history analysis
# ==========================================================================
def persist_night(data_dir: str, rec: NightRecorder, athlete: dict, stamp: datetime) -> str:
    os.makedirs(data_dir, exist_ok=True)
    who = safe_filename(athlete.get("name", ""))
    base = os.path.join(data_dir, f"night_{stamp:%Y%m%d_%H%M%S}" + (f"_{who}" if who else ""))
    ep = [[e.idx, None if e.hr is None else round(e.hr, 1), None if e.hr_sd is None else round(e.hr_sd, 2),
           None if e.rmssd is None else round(e.rmssd, 1), e.stage] for e in rec.epochs]
    with open(base + ".json", "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "athlete": athlete, "metrics": rec.metrics, "epochs": ep}, fh,
                  ensure_ascii=False)
    with open(base + ".csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["clock_time", "epoch", "hr_mean", "hr_sd", "rmssd_ms", "stage"])
        for row in ep:
            w.writerow([datetime.fromtimestamp(rec.t0 + row[0] * EPOCH_S).strftime("%H:%M:%S"), *row])
    return base


def load_nights(data_dir: str) -> List[dict]:
    nights = []
    for path in glob.glob(os.path.join(data_dir, "night_*.json")):
        try:
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
            if "metrics" in d and "epochs" in d:
                d["_path"] = path
                nights.append(d)
        except Exception:
            continue
    nights.sort(key=lambda d: d["metrics"]["start_ts"])
    return nights


def epochs_from_json(rows: list) -> List[Epoch]:
    return [Epoch(r[0], r[1], r[2], r[3], r[4]) for r in rows]


def _clock_h(ts: float, noon_wrap: bool = True) -> float:
    d = datetime.fromtimestamp(ts)
    h = d.hour + d.minute / 60.0
    return h + 24 if (noon_wrap and h < 12) else h


def analyze_history(nights: List[dict], target_h: float) -> List[str]:
    """Trend summary lines over the given nights (oldest -> newest)."""
    ms = [n["metrics"] for n in nights if n["metrics"].get("slept")]
    if not ms:
        return ["No nights with detected sleep yet. Record a night to start tracking."]
    last7, prev7 = ms[-7:], ms[-14:-7]
    avg = lambda arr, k: float(np.mean([m[k] for m in arr if m.get(k) is not None])) \
        if any(m.get(k) is not None for m in arr) else None
    out = [f"{len(ms)} night(s) tracked. Last {len(last7)}: average score {avg(last7, 'score'):.0f}/100, "
           f"sleep {hm(avg(last7, 'tst_min'))}, efficiency {avg(last7, 'efficiency_pct'):.0f}%."]
    if len(prev7) >= 3:
        d = avg(last7, "score") - avg(prev7, "score")
        out.append(f"Score vs the 7 nights before: {d:+.0f} points "
                   f"({'improving' if d >= 3 else 'declining' if d <= -3 else 'stable'}).")
    debt = sum(max(0.0, target_h * 60 - m["tst_min"]) for m in last7)
    out.append(f"Sleep debt over the last {len(last7)} nights: {hm(debt)} against your {target_h:g} h target."
               if debt > 0 else "No sleep debt over the last 7 nights. Target met.")
    if len(last7) >= 4:
        bed = float(np.std([_clock_h(m["onset_ts"]) for m in last7])) * 60
        wk = float(np.std([_clock_h(m["wake_ts"]) for m in last7])) * 60
        verdict = ("very regular" if max(bed, wk) <= 30 else "fairly regular" if max(bed, wk) <= 60
                   else "irregular. A steady schedule improves sleep quality")
        out.append(f"Schedule: fall-asleep time varies ±{bed:.0f} min, wake time ±{wk:.0f} min ({verdict}).")
    hrv, hrv_prev = avg(last7, "avg_rmssd"), avg(ms[:-7] or [], "avg_rmssd")
    if hrv and hrv_prev:
        c = 100 * (hrv - hrv_prev) / hrv_prev
        out.append(f"Overnight HRV: {hrv:.0f} ms ({c:+.0f}% vs earlier nights); "
                   f"sleeping HR {avg(last7, 'avg_hr'):.0f} bpm.")
    best = max(ms, key=lambda m: m["score"])
    worst = min(ms, key=lambda m: m["score"])
    out.append(f"Best night: {datetime.fromtimestamp(best['start_ts']):%d %b} (score {best['score']}). "
               f"Worst night: {datetime.fromtimestamp(worst['start_ts']):%d %b} (score {worst['score']}).")
    return out


def generate_demo_history(n: int, data_dir: str, rest_hr: int, target_h: float, name: str) -> None:
    rng = random.Random()
    today = datetime.now().replace(hour=23, minute=0, second=0, microsecond=0)
    for k in range(n, 0, -1):
        start = today - timedelta(days=k) + timedelta(minutes=rng.randint(-40, 90))
        q = clamp(rng.gauss(0.7, 0.2), 0.2, 1.0)
        rec = record_samples(simulate_night(rng.random(), q, start.timestamp()), rest_hr, target_h)
        persist_night(data_dir, rec, {"name": name, "rest_hr": rest_hr}, start)
        print(f"  {start:%a %d %b}  score {rec.metrics['score']:3d}  ({rec.metrics['quality']})")


# ==========================================================================
# 7. Charts (shared by the live view, the report image and the history tab)
# ==========================================================================
def _style(ax) -> None:
    ax.set_facecolor(PANEL)
    ax.grid(True, color="#2a343f", lw=0.6)
    for sp in ax.spines.values():
        sp.set_color("#2a343f")
    ax.tick_params(colors=MUTED, labelsize=8.5)


def hrv_missing(epochs: List[Epoch]) -> bool:
    """True once >= 5 min of epochs exist and none carries an HRV value."""
    return len(epochs) >= 10 and not any(e.rmssd is not None for e in epochs)


def _time_axis(ax, n_epochs: int) -> None:
    ax.xaxis_date()
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M:%S" if n_epochs * EPOCH_S < 1200 else "%H:%M"))
    ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=3, maxticks=7))


def _xs(start_ts: float, n: int, centre: bool = False) -> np.ndarray:
    base = mdates.date2num(datetime.fromtimestamp(start_ts))
    return base + (np.arange(n) + (0.5 if centre else 0)) * EPOCH_S / 86400.0


def draw_hypnogram(ax, epochs: List[Epoch], start_ts: float, hr_only: bool = False) -> None:
    ax.clear()
    _style(ax)
    ax.set_yticks(list(STAGE_Y.values()))
    ax.set_yticklabels(list(STAGE_Y.keys()))
    ax.set_ylim(-0.7, 3.7)
    for lab, tick in zip(ax.get_yticklabels(), STAGE_Y):
        lab.set_color(STAGE_HEX[tick])
    if epochs:
        xs = _xs(start_ts, len(epochs) + 1)
        i = 0
        while i < len(epochs):
            j, st = i, epochs[i].stage
            while j < len(epochs) and epochs[j].stage == st:
                j += 1
            if st == "Gap":
                ax.axvspan(xs[i], xs[j], color=MUTED, alpha=0.18, lw=0)
            else:
                ax.broken_barh([(xs[i], xs[j] - xs[i])], (STAGE_Y[st] - 0.36, 0.72),
                               facecolors=STAGE_HEX[st], lw=0)
            i = j
        ax.set_xlim(xs[0], xs[-1])
    _time_axis(ax, len(epochs))
    ax.set_title("Sleep stages (estimated from heart rate only: Deep/REM low confidence)" if hr_only
                 else "Sleep stages (estimated)", color=FG, fontsize=9.5, loc="left")


def draw_hr_hrv(ax, ax2, epochs: List[Epoch], start_ts: float, rest_hr: float) -> None:
    for a in (ax, ax2):
        a.clear()
    _style(ax)
    ax2.set_facecolor("none")
    ax2.yaxis.tick_right()                                     # clear() resets a twin axis to the left
    ax2.yaxis.set_label_position("right")
    ax2.tick_params(colors="#38bdf8", labelsize=8.5)
    for sp in ax2.spines.values():
        sp.set_visible(False)
    if epochs:
        xs = _xs(start_ts, len(epochs), centre=True)
        hr = np.array([np.nan if e.hr is None else e.hr for e in epochs])
        rm = np.array([np.nan if e.rmssd is None else e.rmssd for e in epochs])
        if np.isfinite(hr).any():
            ax.plot(xs, hr, color=ACCENT, lw=1.4)
        if np.isfinite(rm).any():
            k = min(6, len(rm))                                # 3-min smoothing (kernel must not exceed data)
            sm = np.convolve(np.nan_to_num(rm, nan=np.nanmean(rm)), np.ones(k) / k, mode="same")
            sm[np.isnan(rm)] = np.nan
            ax2.plot(xs, sm, color="#38bdf8", lw=1.2, alpha=0.8)
        ax.set_xlim(xs[0], xs[-1] + EPOCH_S / 86400.0)
    if hrv_missing(epochs):
        ax2.set_yticks([])
        ax2.set_ylabel("")
        ax.text(0.99, 0.95, "HRV not available (no R-R data from strap)", transform=ax.transAxes,
                color=MUTED, fontsize=8, ha="right", va="top")
    ax.axhline(rest_hr, color=MUTED, ls="--", lw=1)
    ax.text(0.005, rest_hr, " resting HR", transform=ax.get_yaxis_transform(), color=MUTED,
            fontsize=7.5, va="bottom")
    ax.set_ylabel("Heart rate (bpm)", color=ACCENT, fontsize=9)
    ax2.set_ylabel("HRV RMSSD (ms)", color="#38bdf8", fontsize=9)
    _time_axis(ax, len(epochs))


def _stage_bar(ax, m: dict) -> None:
    ax.set_axis_off()
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.text(0, 1.02, "TIME IN STAGE", color=MUTED, fontsize=9, fontweight="bold", va="bottom",
            transform=ax.transAxes)
    total = m["deep_min"] + m["rem_min"] + m["light_min"] + m["waso_min"]
    if total <= 0:
        ax.barh(0.7, 1, height=0.32, color=PANEL2)
        return
    x = 0.0
    for i, (st, mins) in enumerate((("Deep", m["deep_min"]), ("Light", m["light_min"]),
                                    ("REM", m["rem_min"]), ("Awake", m["waso_min"]))):
        w = mins / total
        ax.barh(0.7, w, height=0.32, left=x, color=STAGE_HEX[st])
        if w >= 0.06:
            ax.text(x + w / 2, 0.7, f"{100 * w:.0f}%", color=BG, fontsize=10, fontweight="bold",
                    ha="center", va="center")
        ax.text((i + 0.5) / 4, 0.25, f"{st}  {hm(mins)}", color=STAGE_HEX[st], fontsize=10,
                fontweight="bold", ha="center", va="center")
        x += w


def render_report(path: str, epochs: List[Epoch], m: dict, athlete: dict, insights: List[str]) -> None:
    fig = Figure(figsize=(13, 8.6), dpi=130, facecolor=BG)
    FigureCanvasAgg(fig)
    gs = fig.add_gridspec(4, 1, height_ratios=[1.0, 2.0, 2.6, 0.9], hspace=0.42,
                          left=0.07, right=0.93, top=0.92, bottom=0.075)
    start = datetime.fromtimestamp(m["start_ts"])
    fig.text(0.07, 0.965, "☾ TRACKR", color="#c084fc", fontsize=17, fontweight="bold", va="center")
    fig.text(0.18, 0.965, "SLEEP  ·  Night Report", color=FG, fontsize=14, va="center")
    name = athlete.get("name") or "—"
    fig.text(0.93, 0.965, f"{name}  ·  {start:%a %d %b %Y}  ·  {start:%H:%M}–{clock(m['end_ts'])}",
             color=MUTED, fontsize=10, va="center", ha="right")

    hx = fig.add_subplot(gs[0])
    hx.set_axis_off()
    hx.set_xlim(0, 1)
    hx.set_ylim(0, 1)
    cards = [("SLEEP SCORE", f"{m['score']}  {m['quality']}", QUALITY_HEX.get(m["quality"], FG)),
             ("TIME ASLEEP", hm(m["tst_min"]), FG), ("EFFICIENCY", f"{m['efficiency_pct']:.0f}%", FG),
             ("FELL ASLEEP", f"{clock(m['onset_ts'])}  ({m['latency_min']:.0f} min)", FG),
             ("AWAKENINGS", f"{m['awakenings']}  ·  {m['waso_min']:.0f} min", FG),
             ("SLEEPING HR / HRV", f"{m['avg_hr']:.0f} bpm / {m['avg_rmssd']:.0f} ms"
              if m["avg_hr"] and m["avg_rmssd"] else (f"{m['avg_hr']:.0f} bpm" if m["avg_hr"] else "—"), FG)]
    w = 1 / len(cards)
    for i, (label, value, col) in enumerate(cards):
        hx.add_patch(FancyBboxPatch((i * w, 0.05), w - 0.012, 0.9, boxstyle="round,pad=0,rounding_size=0.02",
                                    fc=PANEL, ec="none", transform=hx.transAxes))
        hx.text(i * w + 0.012, 0.72, label, color=MUTED, fontsize=8, fontweight="bold", va="center")
        hx.text(i * w + 0.012, 0.35, value, color=col, fontsize=12.5, fontweight="bold", va="center")

    draw_hypnogram(fig.add_subplot(gs[1]), epochs, m["start_ts"], hr_only=hrv_missing(epochs))
    ax = fig.add_subplot(gs[2])
    draw_hr_hrv(ax, ax.twinx(), epochs, m["start_ts"], m["rest_hr"])
    ax.set_title("Heart rate and HRV through the night", color=FG, fontsize=9.5, loc="left")
    _stage_bar(fig.add_subplot(gs[3]), m)
    if insights:
        import textwrap
        fig.text(0.07, 0.003, textwrap.fill("  ·  ".join(insights[:2]), 175), color=MUTED, fontsize=8, va="bottom")
    fig.savefig(path, facecolor=BG)


def draw_trends(fig: Figure, nights: List[dict], target_h: float) -> None:
    fig.clear()
    ms = [n["metrics"] for n in nights if n["metrics"].get("slept")]
    if not ms:
        fig.text(0.5, 0.5, "No nights recorded yet", color=MUTED, ha="center", va="center", fontsize=12)
        return
    axs = fig.subplots(2, 2).ravel()
    for a in axs:
        _style(a)
    x = np.arange(len(ms))
    labels = [datetime.fromtimestamp(m["start_ts"]).strftime("%d/%m") for m in ms]
    step = max(1, len(ms) // 7)
    for a in axs:
        a.set_xticks(x[::step])
        a.set_xticklabels(labels[::step], fontsize=8)

    sc = np.array([m["score"] for m in ms])
    axs[0].bar(x, sc, color=[QUALITY_HEX[m["quality"]] for m in ms], width=0.7)
    if len(sc) >= 3:
        k = min(7, len(sc))
        axs[0].plot(x[k - 1:], np.convolve(sc, np.ones(k) / k, mode="valid"), color=FG, lw=1.6)
    axs[0].set_ylim(0, 100)
    axs[0].set_title("Sleep score (line = 7-night average)", color=FG, fontsize=9, loc="left")

    bottom = np.zeros(len(ms))
    for st, key in (("Deep", "deep_min"), ("Light", "light_min"), ("REM", "rem_min")):
        v = np.array([m[key] / 60 for m in ms])
        axs[1].bar(x, v, bottom=bottom, color=STAGE_HEX[st], width=0.7, label=st)
        bottom += v
    axs[1].axhline(target_h, color=FG, ls="--", lw=1)
    axs[1].set_title("Hours asleep by stage (dashed = target)", color=FG, fontsize=9, loc="left")

    hr = [m["avg_hr"] if m["avg_hr"] else np.nan for m in ms]
    rm = [m["avg_rmssd"] if m["avg_rmssd"] else np.nan for m in ms]
    axs[2].plot(x, hr, color=ACCENT, marker="o", ms=3, lw=1.4)
    t2 = axs[2].twinx()
    t2.plot(x, rm, color="#38bdf8", marker="o", ms=3, lw=1.4)
    t2.tick_params(colors="#38bdf8", labelsize=8)
    axs[2].tick_params(axis="y", colors=ACCENT)
    axs[2].set_title("Sleeping HR (red) and HRV (blue)", color=FG, fontsize=9, loc="left")

    bed = [_clock_h(m["onset_ts"]) for m in ms]
    wake = [_clock_h(m["wake_ts"], noon_wrap=False) + 24 for m in ms]
    axs[3].plot(x, bed, color="#c084fc", marker="o", ms=3, lw=1.4, label="Asleep")
    axs[3].plot(x, wake, color=STAGE_HEX["Awake"], marker="o", ms=3, lw=1.4, label="Awake")
    ticks = axs[3].get_yticks()
    axs[3].set_yticks(ticks)
    axs[3].set_yticklabels([f"{int(t) % 24:02d}:00" for t in ticks], fontsize=8)
    axs[3].set_title("Fall-asleep (purple) and wake (orange) time", color=FG, fontsize=9, loc="left")
    fig.subplots_adjust(left=0.06, right=0.95, top=0.93, bottom=0.08, hspace=0.38, wspace=0.28)


# ==========================================================================
# 8. Config
# ==========================================================================
def load_config(path: str) -> Tuple[dict, str]:
    cfg = dict(DEFAULT_CONFIG)
    if not os.path.exists(path):
        return cfg, "No saved config yet. Enter your settings and press Save Config."
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except Exception as exc:
        return cfg, f"Saved config could not be read ({exc}); using defaults."
    cfg.update({k: v for k, v in data.items() if k in DEFAULT_CONFIG})
    if cfg["source"] not in SOURCES.values():
        cfg["source"] = "ble"
    cfg["panel_width"] = int(clamp(cfg.get("panel_width") or 300, 260, 600))
    return cfg, f"Loaded saved config from {path}"


def open_file(path: str) -> None:
    try:
        if sys.platform.startswith("win"):
            os.startfile(path)                                 # type: ignore[attr-defined]
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", path])
    except Exception as exc:
        messagebox.showerror("Open", f"Could not open the file:\n{exc}")


# ==========================================================================
# 9. GUI
# ==========================================================================
class SleepApp(tk.Tk):
    def __init__(self, args: argparse.Namespace):
        super().__init__()
        self.config_path = args.config or CONFIG_PATH
        cfg, cfg_msg = load_config(self.config_path)
        for key in ("name", "source", "ant_id", "age", "rest_hr", "target_hours", "sim_speed", "data_dir"):
            if getattr(args, key, None) is not None:
                cfg[key] = getattr(args, key)
        if args.address:
            cfg["device"] = cfg["device_address"] = args.address
        self.title("TRACKR SLEEP - Sleep Monitor")
        self.geometry("1320x880")
        self.minsize(1100, 800)
        self.configure(bg=BG)

        self.q: queue.Queue = queue.Queue()
        self.worker: Optional[SleepWorker] = None
        self.state = "idle"                      # idle | running
        self.rec: Optional[NightRecorder] = None
        self.detector = HeartRateDetector()
        self.connected = False
        self.last_sample_mono = 0.0
        self.last_redraw = 0.0
        self.scan_map: dict = {}
        self.panel_width = cfg["panel_width"]
        self.auto_connect = bool(cfg["auto_connect"])
        self.data_dir = cfg["data_dir"]
        self.battery_warned = False
        self._ready = False
        self.hist_nights: List[dict] = []
        if cfg["device"] and cfg["device_address"] and cfg["device"] != cfg["device_address"]:
            self.scan_map[cfg["device"]] = cfg["device_address"]

        def txt(v) -> str:
            return "" if v is None else (f"{v:g}" if isinstance(v, float) else str(v))

        self.v_name = tk.StringVar(value=txt(cfg["name"]))
        self.v_source = tk.StringVar(value={v: k for k, v in SOURCES.items()}[cfg["source"]])
        self.v_device = tk.StringVar(value=txt(cfg["device"]))
        self.v_ant = tk.StringVar(value=txt(cfg["ant_id"]))
        self.v_age = tk.StringVar(value=txt(cfg["age"]))
        self.v_rest = tk.StringVar(value=txt(cfg["rest_hr"]))
        self.v_target = tk.StringVar(value=txt(cfg["target_hours"]))
        self.v_speed = tk.StringVar(value=txt(cfg["sim_speed"]))
        self.v_range = tk.StringVar(value="Last 14 nights")

        self._style()
        self._build()
        self._set_buttons()
        self._setup_live_chart()
        self.v_source.trace_add("write", lambda *_: self._on_source_changed())
        self._on_source_changed()
        self._ready = True
        self._refresh_history()
        self._status(cfg_msg)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll)
        self.after(1000, self._tick)
        self.after(1200, self._check_recovery)
        self._tick_n = 0
        self.journal_warned = False
        if self._auto_connect_wanted():
            self.after(500, self._connect_sensor)

    # ------------------------------------------------------------------ styling / layout
    def _style(self) -> None:
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure(".", background=PANEL, foreground=FG, fieldbackground=PANEL2, font=(FONT, 10))
        s.configure("TLabel", background=PANEL, foreground=FG)
        s.configure("TCombobox", fieldbackground=PANEL2, background=PANEL2, foreground=FG, arrowcolor=FG)
        s.map("TCombobox", fieldbackground=[("readonly", PANEL2), ("disabled", PANEL)],
              foreground=[("disabled", MUTED)])
        s.configure("TEntry", fieldbackground=PANEL2, foreground=FG, insertcolor=FG)
        s.configure("TSpinbox", fieldbackground=PANEL2, foreground=FG, arrowcolor=FG)
        for name, bg in (("TButton", PANEL2), ("Start.TButton", "#7c3aed"), ("Stop.TButton", "#d97706"),
                         ("Config.TButton", PANEL2), ("Small.TButton", PANEL2)):
            s.configure(name, background=bg, foreground="white" if name in ("Start.TButton", "Stop.TButton") else FG,
                        padding=(10, 7), borderwidth=0, font=(FONT, 10, "bold"))
            s.map(name, background=[("disabled", PANEL2), ("active", bg)],
                  foreground=[("disabled", MUTED)])
        s.configure("Small.TButton", padding=(6, 3))
        s.configure("TNotebook", background=BG, borderwidth=0)
        s.configure("TNotebook.Tab", background=PANEL2, foreground=MUTED, padding=(18, 8),
                    font=(FONT, 10, "bold"))
        s.map("TNotebook.Tab", background=[("selected", PANEL)], foreground=[("selected", FG)])
        s.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG, rowheight=24,
                    borderwidth=0)
        s.configure("Treeview.Heading", background=PANEL2, foreground=FG, font=(FONT, 9, "bold"))
        s.map("Treeview", background=[("selected", "#4c1d95")])

    def _section(self, parent, title: str) -> tk.Frame:
        tk.Label(parent, text=title.upper(), bg=PANEL, fg=MUTED, font=(FONT, 8, "bold")).pack(
            anchor="w", padx=14, pady=(12, 2))
        f = tk.Frame(parent, bg=PANEL)
        f.pack(fill="x", padx=14)
        f.columnconfigure(1, weight=1)
        return f

    def _row(self, f, r: int, label: str, widget):
        tk.Label(f, text=label, bg=PANEL, fg=FG, font=(FONT, 9)).grid(row=r, column=0, sticky="w", pady=3)
        widget.grid(row=r, column=1, sticky="ew", padx=(8, 0), pady=3)
        return widget

    def _build(self) -> None:
        hdr = tk.Frame(self, bg=BG)
        hdr.pack(fill="x", padx=16, pady=(12, 6))
        tk.Label(hdr, text="☾ TRACKR", bg=BG, fg="#c084fc", font=(FONT, 20, "bold")).pack(side="left")
        tk.Label(hdr, text=" SLEEP  ·  Monitor & Analysis", bg=BG, fg=FG, font=(FONT, 16)).pack(
            side="left", pady=(4, 0))
        self.state_lbl = tk.Label(hdr, text="READY", bg=PANEL2, fg=FG, font=(FONT, 10, "bold"), padx=10, pady=3)
        self.state_lbl.pack(side="right")
        self.conn_lbl = tk.Label(hdr, text="● Not connected", bg=BG, fg=MUTED, font=(FONT, 10))
        self.conn_lbl.pack(side="right", padx=12)

        self.status_lbl = tk.Label(self, text="", bg=PANEL2, fg=MUTED, anchor="w", padx=12, pady=5,
                                   font=(FONT, 9))
        self.status_lbl.pack(fill="x", side="bottom")

        paned = ttk.PanedWindow(self, orient="horizontal")
        paned.pack(fill="both", expand=True, padx=16, pady=(0, 8))
        left = tk.Frame(paned, bg=PANEL, width=self.panel_width)
        paned.add(left, weight=0)
        self.lockable: List[tk.Widget] = []

        f = self._section(left, "Sensor")
        self.lockable.append(self._row(f, 0, "Connection", ttk.Combobox(
            f, textvariable=self.v_source, values=list(SOURCES), state="readonly", width=16)))
        dev = tk.Frame(f, bg=PANEL)
        self.dev_cb = ttk.Combobox(dev, textvariable=self.v_device, width=14)
        self.dev_cb.pack(side="left", fill="x", expand=True)
        self.scan_btn = ttk.Button(dev, text="Scan", style="Small.TButton", command=self._scan)
        self.scan_btn.pack(side="left", padx=(4, 0))
        self._row(f, 1, "BLE device", dev)
        self.lockable.append(self.dev_cb)
        self.ant_entry = ttk.Entry(f, textvariable=self.v_ant, width=10)
        self.lockable.append(self._row(f, 2, "ANT+ ID (0=any)", self.ant_entry))
        self.speed_entry = ttk.Entry(f, textvariable=self.v_speed, width=10)
        self.lockable.append(self._row(f, 3, "Simulator speed ×", self.speed_entry))

        f = self._section(left, "Sleeper")
        self.lockable.append(self._row(f, 0, "Name", ttk.Entry(f, textvariable=self.v_name, width=16)))
        self.lockable.append(self._row(f, 1, "Age", ttk.Spinbox(f, from_=10, to=100, textvariable=self.v_age, width=8)))
        self.lockable.append(self._row(f, 2, "Resting HR (awake)",
                                       ttk.Spinbox(f, from_=30, to=120, textvariable=self.v_rest, width=8)))
        self.lockable.append(self._row(f, 3, "Sleep target (h)",
                                       ttk.Spinbox(f, from_=3, to=14, increment=0.5, textvariable=self.v_target, width=8)))

        ctl = tk.Frame(left, bg=PANEL)
        ctl.pack(fill="x", padx=14, pady=(14, 4))
        ctl.columnconfigure((0, 1), weight=1, uniform="b")
        self.btn_start = ttk.Button(ctl, text="☾  Start Sleep", style="Start.TButton", command=self.start)
        self.btn_stop = ttk.Button(ctl, text="☀  Wake up", style="Stop.TButton", command=self.stop)
        self.btn_start.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.btn_stop.grid(row=0, column=1, sticky="ew", padx=(4, 0))
        self.btn_config = ttk.Button(left, text="Save Config", style="Config.TButton", command=self.save_config)
        self.btn_config.pack(fill="x", padx=14, pady=(10, 2))
        tk.Label(left, text="Strap on, electrodes moist, then Start Sleep.\nSaved settings load at startup.",
                 bg=PANEL, fg=MUTED, font=(FONT, 8), justify="left").pack(anchor="w", padx=14, pady=(2, 0))

        right = tk.Frame(paned, bg=BG)
        paned.add(right, weight=1)
        nb = ttk.Notebook(right)
        nb.pack(fill="both", expand=True)
        self.tab_tonight = tk.Frame(nb, bg=BG)
        self.tab_hist = tk.Frame(nb, bg=BG)
        nb.add(self.tab_tonight, text="  Tonight  ")
        nb.add(self.tab_hist, text="  History & Trends  ")
        self._build_tonight()
        self._build_history()

    def _build_tonight(self) -> None:
        top = tk.Frame(self.tab_tonight, bg=BG)
        top.pack(fill="x", pady=(8, 0))
        hrcard = tk.Frame(top, bg=PANEL, padx=18, pady=8, width=250, height=150)
        hrcard.pack(side="left", fill="y")
        hrcard.pack_propagate(False)
        tk.Label(hrcard, text="HEART RATE", bg=PANEL, fg=MUTED, font=(FONT, 8, "bold")).pack(anchor="w")
        line = tk.Frame(hrcard, bg=PANEL)
        line.pack(anchor="w")
        self.hr_lbl = tk.Label(line, text="--", bg=PANEL, fg=FG, font=(FONT, 46, "bold"))
        self.hr_lbl.pack(side="left")
        tk.Label(line, text="bpm", bg=PANEL, fg=MUTED, font=(FONT, 13)).pack(side="left", anchor="s", pady=(0, 14))
        self.stage_lbl = tk.Label(hrcard, text="—", bg=PANEL, fg=MUTED, font=(FONT, 13, "bold"))
        self.stage_lbl.pack(anchor="w")

        grid = tk.Frame(top, bg=BG)
        grid.pack(side="left", fill="both", expand=True, padx=(8, 0))
        names = [("elapsed", "In bed"), ("asleep", "Asleep so far"), ("hrv", "HRV (RMSSD)"),
                 ("battery", "Sensor battery"), ("signal", "Signal"), ("lowhr", "Lowest HR"),
                 ("awk", "Awakenings"), ("score", "Score (live)")]
        self.cards = {}
        for i, (key, title) in enumerate(names):
            c = tk.Frame(grid, bg=PANEL, padx=10, pady=6)
            c.grid(row=i // 4, column=i % 4, sticky="nsew", padx=3, pady=3)
            grid.columnconfigure(i % 4, weight=1, uniform="c")
            grid.rowconfigure(i // 4, weight=1)
            tk.Label(c, text=title.upper(), bg=PANEL, fg=MUTED, font=(FONT, 8, "bold")).pack(anchor="w")
            self.cards[key] = tk.Label(c, text="--", bg=PANEL, fg=FG, font=(FONT, 20, "bold"))
            self.cards[key].pack(anchor="w")

        chart = tk.Frame(self.tab_tonight, bg=PANEL)
        chart.pack(fill="both", expand=True, pady=(8, 0))
        self.fig = Figure(figsize=(8, 4), dpi=100, facecolor=PANEL)
        gs = self.fig.add_gridspec(2, 1, height_ratios=[1, 1.5], hspace=0.45, left=0.08, right=0.92,
                                   top=0.93, bottom=0.09)
        self.ax_hyp = self.fig.add_subplot(gs[0])
        self.ax_hr = self.fig.add_subplot(gs[1])
        self.ax_rm = self.ax_hr.twinx()
        self.canvas = FigureCanvasTkAgg(self.fig, master=chart)
        self.canvas.get_tk_widget().configure(bg=PANEL, highlightthickness=0)
        self.canvas.get_tk_widget().pack(fill="both", expand=True, padx=6, pady=6)

        self.txt_tonight = tk.Text(self.tab_tonight, height=9, bg=PANEL, fg=FG, relief="flat", wrap="word",
                                   font=(FONT, 10), padx=12, pady=8, state="disabled")
        self.txt_tonight.pack(fill="x", pady=(8, 8))
        self._set_text(self.txt_tonight,
                       "Press Start Sleep at bedtime and Wake up in the morning.\n"
                       "Your sleep analysis and score will appear here, and every night is added to History & Trends.")

    def _build_history(self) -> None:
        bar = tk.Frame(self.tab_hist, bg=BG)
        bar.pack(fill="x", pady=(8, 4))
        cb = ttk.Combobox(bar, textvariable=self.v_range, state="readonly", width=16,
                          values=["Last 7 nights", "Last 14 nights", "Last 30 nights", "All nights"])
        cb.pack(side="left")
        cb.bind("<<ComboboxSelected>>", lambda e: self._refresh_history())
        for text, cmd in (("Refresh", self._refresh_history), ("Open report", self._open_report),
                          ("Delete night", self._delete_night)):
            ttk.Button(bar, text=text, style="Small.TButton", command=cmd).pack(side="left", padx=(8, 0))
        cols = [("date", "Date", 90), ("bed", "Asleep", 60), ("wake", "Wake", 60), ("tst", "Slept", 70),
                ("eff", "Eff %", 55), ("deep", "Deep %", 60), ("rem", "REM %", 60), ("hr", "HR", 50),
                ("hrv", "HRV", 50), ("score", "Score", 80)]
        self.tree = ttk.Treeview(self.tab_hist, columns=[c[0] for c in cols], show="headings", height=6)
        for key, title, w in cols:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=w, anchor="center")
        self.tree.pack(fill="x")
        self.tree.bind("<Double-1>", lambda e: self._open_report())
        body = tk.Frame(self.tab_hist, bg=BG)
        body.pack(fill="both", expand=True, pady=(6, 8))
        self.txt_hist = tk.Text(body, width=44, bg=PANEL, fg=FG, relief="flat", wrap="word",
                                font=(FONT, 10), padx=12, pady=8, state="disabled")
        self.txt_hist.pack(side="left", fill="y")
        cf = tk.Frame(body, bg=PANEL)
        cf.pack(side="left", fill="both", expand=True, padx=(8, 0))
        self.fig_hist = Figure(figsize=(7, 4), dpi=100, facecolor=PANEL)
        self.canvas_hist = FigureCanvasTkAgg(self.fig_hist, master=cf)
        self.canvas_hist.get_tk_widget().configure(bg=PANEL, highlightthickness=0)
        self.canvas_hist.get_tk_widget().pack(fill="both", expand=True, padx=6, pady=6)

    # ------------------------------------------------------------------ small helpers
    def _status(self, msg: str) -> None:
        log.info("status: %s", msg)
        self.status_lbl.config(text=msg)

    def report_callback_exception(self, exc, val, tb) -> None:
        log.error("Tk callback error", exc_info=(exc, val, tb))
        self.status_lbl.config(text=f"Error: {val}")

    def _journal_path(self) -> str:
        return os.path.join(self.data_dir, JOURNAL_NAME)

    def _athlete(self, rest: float) -> dict:
        src = SOURCES.get(self.v_source.get(), "ble")
        return {"name": self.v_name.get().strip(), "age": self._int(self.v_age, 30, 10, 100),
                "rest_hr": rest, "source": src}

    @staticmethod
    def _set_text(w: tk.Text, text: str) -> None:
        w.config(state="normal")
        w.delete("1.0", "end")
        w.insert("1.0", text)
        w.config(state="disabled")

    def _set_card(self, key: str, text: str, fg: str = FG) -> None:
        lbl = self.cards[key]
        if lbl.cget("text") != text or lbl.cget("fg") != fg:
            lbl.config(text=text, fg=fg)

    def _int(self, var: tk.StringVar, default, lo: int, hi: int):
        s = var.get().strip()
        if not s:
            return default
        v = int(float(s))
        if not lo <= v <= hi:
            raise ValueError
        return v

    def _profile(self) -> Optional[Tuple[int, int, float]]:
        try:
            age = self._int(self.v_age, 30, 10, 100)
            rest = self._int(self.v_rest, 60, 30, 120)
            target = float(self.v_target.get() or 8)
            if not 3 <= target <= 14:
                raise ValueError
            return age, rest, target
        except ValueError:
            messagebox.showerror("Settings", "Please check the settings:\nage 10-100, resting HR 30-120, "
                                 "sleep target 3-14 hours.")
            return None

    def _set_buttons(self) -> None:
        run = self.state == "running"
        self.btn_start.config(state="disabled" if run else "normal")
        self.btn_stop.config(state="normal" if run else "disabled")
        for w in self.lockable:
            if isinstance(w, ttk.Combobox) and w is not self.dev_cb:
                w.config(state="disabled" if run else "readonly")
            else:
                w.config(state="disabled" if run else "normal")
        self.scan_btn.config(state="disabled" if run else "normal")
        if not run:
            self._on_source_changed()

    # ------------------------------------------------------------------ connection
    def _on_source_changed(self) -> None:
        if self.state != "idle":
            return
        src = SOURCES.get(self.v_source.get(), "ble")
        self.dev_cb.config(state="normal" if src == "ble" else "disabled")
        self.scan_btn.config(state="normal" if src == "ble" else "disabled")
        self.ant_entry.config(state="normal" if src == "ant" else "disabled")
        self.speed_entry.config(state="normal" if src == "sim" else "disabled")
        if self._ready:
            self._disconnect()
            if self._auto_connect_wanted():
                self._connect_sensor()

    def _ble_address(self) -> Optional[str]:
        dev = self.v_device.get().strip()
        return self.scan_map.get(dev, dev) or None

    def _auto_connect_wanted(self) -> bool:
        return self.auto_connect and SOURCES.get(self.v_source.get()) == "ble" and self._ble_address() is not None

    def _connect_sensor(self) -> None:
        if self.worker is not None:
            return
        src = SOURCES[self.v_source.get()]
        address = self._ble_address() if src == "ble" else None
        try:
            speed = float(self.v_speed.get() or 120)
        except ValueError:
            speed = 120.0
        try:
            ant = int(float(self.v_ant.get() or 0))
        except ValueError:
            ant = 0
        self.detector = HeartRateDetector()
        self.worker = SleepWorker(src, address, ant, self.q, speed)
        self.worker.start()
        self._status("Connecting to sensor...")

    def _disconnect(self) -> None:
        if self.worker is not None:
            self.worker.stop()
            self.worker = None
        self._set_conn(False)

    def _set_conn(self, on: bool, src: str = "") -> None:
        self.connected = on
        if on:
            self.conn_lbl.config(text=f"● Connected ({src})", fg="#22c55e")
        else:
            self.conn_lbl.config(text="● Not connected", fg=MUTED)
            self.hr_lbl.config(text="--", fg=FG)
            self._set_card("battery", "--")

    def _scan(self) -> None:
        import threading
        self.scan_btn.config(state="disabled")

        def job():
            try:
                hits = asyncio.run(ble_scan(lambda m: self.q.put(("status", m))))
            except Exception as exc:
                self.q.put(("status", f"Scan failed: {exc}"))
                hits = []
            self.q.put(("scan", hits))
        threading.Thread(target=job, daemon=True).start()

    # ------------------------------------------------------------------ session control
    def start(self) -> None:
        prof = self._profile()
        if prof is None or self.state != "idle":
            return
        _age, rest, target = prof
        if os.path.exists(self._journal_path()) and read_journal(self._journal_path()) is not None:
            messagebox.showinfo("Unfinished recording", "An unfinished sleep recording is still waiting to be "
                                "recovered. Restart the app to resume or save it first.")
            return
        rec = NightRecorder(rest, target, Journal(self._journal_path()), self._athlete(rest))
        self._begin_session(rec)

    def _begin_session(self, rec: NightRecorder, resumed: bool = False) -> None:
        if self.worker is None:
            self._connect_sensor()
        if resumed:
            rec.journal.resume()
        self.rec = rec
        self.state = "running"
        self.battery_warned = False
        self.journal_warned = False
        self._set_buttons()
        keep_awake(True)
        self.state_lbl.config(text="☾ SLEEPING   00:00", fg="#c084fc")
        log.info("Session %s (rest %s, target %s h)", "RESUMED" if resumed else "started", rec.rest_hr, rec.target_h)
        self._status("Recording resumed after interruption." if resumed
                     else "Sleep recording started. The night is saved continuously. Good night!")
        self._set_text(self.txt_tonight, "Recording… Sleep stages are estimated live after the first 10 minutes "
                       "and refined when you press Wake up.")
        self._redraw_live()

    def stop(self) -> None:
        if self.state != "running" or self.rec is None:
            return
        if self.rec.elapsed < MIN_SESSION_MIN * 60:
            ans = messagebox.askyesnocancel(
                "Wake up", f"This recording is shorter than {MIN_SESSION_MIN} minutes.\n\n"
                           "Yes = save it anyway    No = discard it    Cancel = keep recording")
            if ans is None:
                return
            if ans is False:
                if self.rec.journal is not None:
                    self.rec.journal.delete()
                self._end_session()
                self._status("Recording discarded.")
                return
        rec = self.rec
        log.info("Wake up pressed after %s", fmt_time(rec.elapsed))
        self._save_and_show(rec, self._athlete(rec.rest_hr), datetime.now())
        self._end_session(keep_charts=True)

    def _save_and_show(self, rec: NightRecorder, athlete: dict, stamp: datetime) -> None:
        try:
            m, insights, base, warn = finalize_night(rec, self.data_dir, athlete, stamp)
        except OSError as exc:
            m = rec.metrics or rec.finish()
            insights = night_insights(m, [])
            messagebox.showerror("Save", f"Could not save the night:\n{exc}\n\nThe recording is kept in\n"
                                 f"{os.path.abspath(self._journal_path())}\nand will be offered for recovery "
                                 "at the next start.")
        else:
            if warn:
                messagebox.showwarning("Report", f"The data was saved, but the report image failed:\n{warn}")
            self._status(f"Night saved to {os.path.abspath(base)}.json")
        self.rec = rec
        self._redraw_live(final=True)
        self._set_text(self.txt_tonight, format_night_text(m, insights))
        self._refresh_history()

    def _check_recovery(self) -> None:
        """At startup: offer to resume / save a night that was interrupted (crash, closed terminal...)."""
        path = self._journal_path()
        if self.state != "idle" or not os.path.exists(path):
            return
        data = read_journal(path)
        if data is None:                                         # empty / unreadable journal
            try:
                os.remove(path)
            except OSError:
                pass
            return
        meta, eps = data
        mins = len(eps) * EPOCH_S / 60
        start = datetime.fromtimestamp(meta["start_ts"])
        wall_start = meta.get("started_wall", meta["start_ts"])
        ago_min = (time.time() - (wall_start + len(eps) * EPOCH_S)) / 60
        athlete = meta.get("athlete") or {}
        can_resume = 0 <= ago_min < 360 and athlete.get("source") != "sim"
        log.warning("Unfinished recording found: %d epochs, last data %.0f min ago", len(eps), ago_min)
        head = (f"A sleep recording that started {start:%a %d %b %H:%M} stopped unexpectedly after "
                f"{hm(mins)} of data (last data {max(0, ago_min):.0f} min ago).\n\n")
        if can_resume:
            ans = messagebox.askyesnocancel("Unfinished sleep recording", head +
                                            "Yes = RESUME: keep recording into the same night\n"
                                            "No = SAVE it as it is\nCancel = decide later")
            if ans is None:
                return
            resume = ans
        else:
            if not messagebox.askyesno("Unfinished sleep recording", head + "Save the recovered data as a night?"):
                try:                                             # keep the data, but stop asking
                    os.replace(path, os.path.join(self.data_dir, f"_unsaved_{start:%Y%m%d_%H%M%S}.jsonl"))
                except OSError:
                    pass
                return
            resume = False
        rec = recorder_from_journal(meta, eps, Journal(path))
        if resume:
            self.v_rest.set(f"{rec.rest_hr:g}")
            self.v_target.set(f"{rec.target_h:g}")
            if athlete.get("name"):
                self.v_name.set(athlete["name"])
            self._begin_session(rec, resumed=True)
        else:
            self._save_and_show(rec, athlete, datetime.fromtimestamp(wall_start))

    def _end_session(self, keep_charts: bool = False) -> None:
        self.state = "idle"
        keep_awake(False)
        self.state_lbl.config(text="READY", fg=FG)
        self._set_buttons()
        if not self._auto_connect_wanted():
            self._disconnect()
        if not keep_charts:
            self.rec = None
            self._setup_live_chart()

    # ------------------------------------------------------------------ queue / live display
    def _poll(self) -> None:
        try:
            self._poll_once()
        except Exception as exc:                                # keep the app alive whatever happens
            self._status(f"Display error: {exc}")
        finally:
            self.after(100, self._poll)

    def _poll_once(self) -> None:
        try:
            for _ in range(600):
                kind, payload = self.q.get_nowait()
                if kind == "sample":
                    self._on_sample(payload)
                elif kind == "status":
                    self._status(payload)
                elif kind == "scan":
                    self.scan_btn.config(state="normal" if self.state == "idle" else "disabled")
                    self.scan_map = {f"{n} ({a})": a for n, a, _ in payload}
                    self.dev_cb.config(values=list(self.scan_map))
                    if payload:
                        self.v_device.set(next(iter(self.scan_map)))
                elif kind == "disconnected":
                    if payload is self.worker:
                        self.worker = None
                        self._set_conn(False)
                        if self.state == "running":
                            self._status("Sensor disconnected. Retrying in 10 s...")
                            self.after(10000, self._retry_connect)
        except queue.Empty:
            pass
        if self.state == "running" and self.rec and self.rec.dirty and time.monotonic() - self.last_redraw > 1.0:
            self._redraw_live()

    def _retry_connect(self) -> None:
        if self.state == "running" and self.worker is None:
            self._connect_sensor()

    def _on_sample(self, raw: RawSample) -> None:
        self.last_sample_mono = time.monotonic()
        if not self.connected:
            self._set_conn(True, raw.source)
        hr, conf, acc, _rej = self.detector.process(raw)
        for msg in self.detector.validator.pop_messages():
            self._status(msg)
        rmssd = self.detector.rmssd()
        stage = "—"
        if self.state == "running" and self.rec is not None:
            self.rec.add(raw, hr, acc)
            stage = self.rec.live_stage()
        self.hr_lbl.config(text=f"{hr:.0f}" if hr > 0 else "--", fg=STAGE_HEX.get(stage, FG))
        self.stage_lbl.config(text=stage if self.state == "running" else "Ready",
                              fg=STAGE_HEX.get(stage, MUTED))
        if raw.contact is False:
            self._set_card("signal", "No contact", ACCENT)
        else:
            self._set_card("signal", f"{conf * 100:.0f}%", "#22c55e" if conf >= 0.7 else "#f59e0b" if conf >= 0.4 else ACCENT)
        st = self.detector.rr_status
        self._set_card("hrv", f"{rmssd:.0f} ms" if rmssd else "n/a" if st in ("synthetic", "no_rr") else "--",
                       MUTED if st in ("synthetic", "no_rr") else FG)
        if raw.battery is not None:
            col = "#22c55e" if raw.battery > 50 else "#f59e0b" if raw.battery > 20 else ACCENT
            self._set_card("battery", f"{raw.battery}%", col)
            if raw.battery <= 15 and not self.battery_warned and self.state == "running":
                self.battery_warned = True
                self._status(f"⚠ Strap battery is low ({raw.battery}%). It may die before morning.")
        if self.state == "running" and self.rec:
            self._update_cards()

    def _update_cards(self) -> None:
        rec = self.rec
        self._set_card("elapsed", fmt_time(rec.elapsed))
        self._set_card("asleep", hm(rec.asleep_min()) if rec.onset is not None else "--")
        eps = rec.epochs
        hrs = [e.hr for e in eps if e.hr is not None]
        self._set_card("lowhr", f"{min(hrs):.0f}" if hrs else "--")
        if rec.onset is not None and rec.wake is not None:
            within = eps[rec.onset:rec.wake]
            n_awk = sum(1 for i, e in enumerate(within) if e.stage == "Awake" and (i == 0 or within[i - 1].stage != "Awake"))
            self._set_card("awk", str(n_awk))
            m = summarize(eps, rec.rest_hr, rec.target_h, rec.t0, rec.onset, rec.wake)
            self._set_card("score", f"{m['score']}", QUALITY_HEX.get(m["quality"], FG))
        else:
            self._set_card("awk", "--")
            self._set_card("score", "--")

    def _setup_live_chart(self) -> None:
        for lbl in self.cards.values():
            lbl.config(text="--", fg=FG)
        self.stage_lbl.config(text="—", fg=MUTED)
        draw_hypnogram(self.ax_hyp, [], time.time())
        draw_hr_hrv(self.ax_hr, self.ax_rm, [], time.time(), self._rest_hr_safe())
        self.canvas.draw_idle()

    def _rest_hr_safe(self) -> int:
        try:
            return self._int(self.v_rest, 60, 30, 120)
        except ValueError:
            return 60

    def _redraw_live(self, final: bool = False) -> None:
        self.last_redraw = time.monotonic()
        rec = self.rec
        if rec is None:
            return
        rec.dirty = False
        if rec.t0 is None:
            return
        draw_hypnogram(self.ax_hyp, rec.epochs, rec.t0,
                       hr_only=hrv_missing(rec.epochs))
        draw_hr_hrv(self.ax_hr, self.ax_rm, rec.epochs, rec.t0, rec.rest_hr)
        if final:
            self.ax_hyp.set_title("Sleep stages (final analysis)", color=FG, fontsize=9.5, loc="left")
        self.canvas.draw_idle()

    def _tick(self) -> None:
        self._tick_n += 1
        if self.state == "running" and self.rec:
            if self._tick_n % 600 == 0:                          # every 10 min, for post-mortems
                log.info("heartbeat: %s recorded, %d epochs, last sample %.0f s ago", fmt_time(self.rec.elapsed),
                         len(self.rec.epochs), time.monotonic() - self.last_sample_mono)
            if self.rec.journal is not None and self.rec.journal.failed and not self.journal_warned:
                self.journal_warned = True
                self._status("⚠ Could not write the safety record to disk. Check free space / folder permissions.")
        if self.state == "running" and self.rec:
            self.state_lbl.config(text=f"☾ SLEEPING   {fmt_time(self.rec.elapsed)}")
        if self.connected and time.monotonic() - self.last_sample_mono > 6:
            self.hr_lbl.config(text="--", fg=MUTED)
            self.conn_lbl.config(text="● No signal", fg="#f59e0b")
        self.after(1000, self._tick)

    # ------------------------------------------------------------------ history
    def _refresh_history(self) -> None:
        nights = load_nights(self.data_dir)
        lim = {"Last 7 nights": 7, "Last 14 nights": 14, "Last 30 nights": 30}.get(self.v_range.get())
        self.hist_nights = nights[-lim:] if lim else nights
        self.tree.delete(*self.tree.get_children())
        for n in reversed(self.hist_nights):
            m = n["metrics"]
            d = datetime.fromtimestamp(m["start_ts"])
            if m.get("slept"):
                vals = (f"{d:%a %d %b}", clock(m["onset_ts"]), clock(m["wake_ts"]), hm(m["tst_min"]),
                        f"{m['efficiency_pct']:.0f}", f"{m['deep_pct']:.0f}", f"{m['rem_pct']:.0f}",
                        f"{m['avg_hr']:.0f}" if m["avg_hr"] else "—",
                        f"{m['avg_rmssd']:.0f}" if m["avg_rmssd"] else "—", f"{m['score']} {m['quality']}")
            else:
                vals = (f"{d:%a %d %b}", "—", "—", "—", "—", "—", "—", "—", "—", "No sleep")
            self.tree.insert("", "end", iid=n["_path"], values=vals)
        try:
            target = float(self.v_target.get() or 8)
        except ValueError:
            target = 8.0
        self._set_text(self.txt_hist, "TRENDS\n\n" + "\n\n".join("• " + s for s in analyze_history(self.hist_nights, target)))
        draw_trends(self.fig_hist, self.hist_nights, target)
        self.canvas_hist.draw_idle()

    def _selected_base(self) -> Optional[str]:
        sel = self.tree.selection()
        return os.path.splitext(sel[0])[0] if sel else None

    def _open_report(self) -> None:
        base = self._selected_base()
        if not base:
            messagebox.showinfo("Open report", "Select a night in the table first.")
        elif os.path.exists(base + ".png"):
            open_file(os.path.abspath(base + ".png"))
        else:
            messagebox.showinfo("Open report", "This night has no report image.")

    def _delete_night(self) -> None:
        base = self._selected_base()
        if not base:
            messagebox.showinfo("Delete", "Select a night in the table first.")
            return
        if messagebox.askyesno("Delete night", "Delete this night (JSON, CSV and report)? This cannot be undone."):
            for ext in (".json", ".csv", ".png"):
                try:
                    os.remove(base + ext)
                except OSError:
                    pass
            self._refresh_history()

    # ------------------------------------------------------------------ config / quit
    def save_config(self) -> None:
        prof = self._profile()
        if prof is None:
            return
        age, rest, target = prof
        dev = self.v_device.get().strip()
        try:
            ant = int(float(self.v_ant.get() or 0))
            speed = float(self.v_speed.get() or 120)
        except ValueError:
            messagebox.showerror("Save Config", "ANT+ ID and simulator speed must be numbers.")
            return
        cfg = {"name": self.v_name.get().strip(), "source": SOURCES.get(self.v_source.get(), "ble"),
               "device": dev, "device_address": self.scan_map.get(dev, dev), "ant_id": ant, "age": age,
               "rest_hr": rest, "target_hours": target, "sim_speed": speed, "panel_width": self.panel_width,
               "auto_connect": self.auto_connect, "data_dir": self.data_dir}
        try:
            write_config(self.config_path, cfg)
        except OSError as exc:
            messagebox.showerror("Save Config", f"Could not save the config:\n{exc}")
            return
        self._status(f"Config saved to {self.config_path}.")
        self.btn_config.config(text="✓  Saved")
        self.after(1800, lambda: self.btn_config.config(text="Save Config"))

    def _on_close(self) -> None:
        log.info("Window closed by user (state=%s)", self.state)
        if self.state == "running":
            ans = messagebox.askyesnocancel("Quit", "A sleep recording is in progress.\nSave it before quitting?")
            if ans is None:
                return
            if ans:
                self.stop()
                if self.state == "running":                     # user cancelled the short-session prompt
                    return
        self._disconnect()
        self.destroy()


# ==========================================================================
# Entry point
# ==========================================================================
_diag_refs: list = []


def install_diagnostics(data_dir: str) -> None:
    """Log file + crash dump + Windows console/logoff/shutdown events, to learn why a night was cut short."""
    try:
        os.makedirs(data_dir, exist_ok=True)
        logging.basicConfig(filename=os.path.join(data_dir, "trackr_sleep.log"), level=logging.INFO,
                            format="%(asctime)s %(levelname)s %(message)s")
        fh = open(os.path.join(data_dir, "trackr_sleep_crash.log"), "a")
        _diag_refs.append(fh)
        faulthandler.enable(fh)
    except OSError:
        return

    def hook(et, ev, tb):
        log.critical("Unhandled exception", exc_info=(et, ev, tb))
        sys.__excepthook__(et, ev, tb)
    sys.excepthook = hook
    threading.excepthook = lambda a: log.error("Thread %s died", a.thread.name if a.thread else "?",
                                               exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    atexit.register(lambda: log.info("Process exiting (normal interpreter shutdown)"))
    log.info("=== TRACKR SLEEP started: pid %s, python %s (%s)", os.getpid(), sys.version.split()[0], sys.executable)
    if sys.platform.startswith("win"):
        try:
            import ctypes
            names = {0: "CTRL_C", 1: "CTRL_BREAK", 2: "CONSOLE WINDOW CLOSED", 5: "USER LOGOFF", 6: "SYSTEM SHUTDOWN"}
            proto = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)

            def handler(ev):
                log.warning("Windows console event: %s (%s)", ev, names.get(ev, "?"))
                return False                                     # let Windows carry on as usual
            cb = proto(handler)
            _diag_refs.append(cb)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(cb, True)
        except Exception as exc:
            log.warning("Console event logging unavailable: %s", exc)


def main() -> None:
    ap = argparse.ArgumentParser(description="TRACKR SLEEP monitor. Options override the saved config for this run.")
    ap.add_argument("--config", help=f"config file (default {CONFIG_PATH})")
    ap.add_argument("--name")
    ap.add_argument("--source", choices=["ble", "ant", "sim"])
    ap.add_argument("--address", help="BLE address/UUID of the strap")
    ap.add_argument("--ant-id", type=int)
    ap.add_argument("--age", type=int)
    ap.add_argument("--rest-hr", type=int, help="resting heart rate while awake")
    ap.add_argument("--target-hours", type=float, help="nightly sleep target (default 8)")
    ap.add_argument("--sim-speed", type=float, help="simulator fast-forward factor (default 120)")
    ap.add_argument("--data-dir", help=f"folder for saved nights (default {SLEEP_DIR})")
    ap.add_argument("--recover", action="store_true", help="save an interrupted night from its journal and exit")
    ap.add_argument("--history", action="store_true", help="print the trend analysis and exit")
    ap.add_argument("--demo-history", type=int, metavar="N", help="create N synthetic nights and exit")
    args = ap.parse_args()

    cfg, _ = load_config(args.config or CONFIG_PATH)
    data_dir = args.data_dir or cfg["data_dir"]
    rest = args.rest_hr or cfg["rest_hr"]
    target = args.target_hours or cfg["target_hours"]

    if args.recover:
        path = os.path.join(data_dir, JOURNAL_NAME)
        data = read_journal(path)
        if data is None:
            print(f"No unfinished recording found in {os.path.abspath(data_dir)}")
            return
        meta, eps = data
        rec = recorder_from_journal(meta, eps, Journal(path))
        m, ins, base, warn = finalize_night(rec, data_dir, meta.get("athlete") or {},
                                            datetime.fromtimestamp(meta.get("started_wall", meta["start_ts"])))
        print(f"Recovered {len(eps) * EPOCH_S / 3600:.1f} h of data -> {os.path.abspath(base)}.json")
        print(format_night_text(m, ins))
        return
    if not (args.demo_history or args.history):
        install_diagnostics(data_dir)
    if args.demo_history:
        print(f"Creating {args.demo_history} synthetic nights in {os.path.abspath(data_dir)} ...")
        generate_demo_history(args.demo_history, data_dir, rest, target, args.name or cfg["name"])
        return
    if args.history:
        nights = load_nights(data_dir)
        print(f"{len(nights)} night(s) in {os.path.abspath(data_dir)}\n")
        for n in nights:
            m = n["metrics"]
            d = datetime.fromtimestamp(m["start_ts"])
            print(f"{d:%a %d %b}  asleep {hm(m['tst_min']):>7}  eff {m['efficiency_pct']:3.0f}%  "
                  f"deep {m['deep_pct']:2.0f}%  rem {m['rem_pct']:2.0f}%  score {m['score']:3d} {m['quality']}")
        print()
        for line in analyze_history(nights, target):
            print("•", line)
        return

    if sys.platform.startswith("win"):
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    SleepApp(args).mainloop()


if __name__ == "__main__":
    main()

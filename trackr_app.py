#!/usr/bin/env python3
"""
TRACKR HEART RATE - Training + Database (one app, two tabs)
===========================================================

* Training tab  : live heart rate from the TRACKR HEART RATE strap (Bluetooth LE, ANT+ or the
                  simulator), zones, TRIMP, calories, HRV, session CSV + report PNG
                  (this is the former trackr_hr.py).
* Database tab  : combines session CSV files into an SQLite database (the former trackr_db.py):
                  import files / folders, athlete profile, recalculate, sessions, weekly totals,
                  heart rate recovery (HRR60), fitness / fatigue (CTL / ATL / TSB), and export of
                  every report as a CSV file.

Install
-------
    pip install matplotlib numpy     # required (Tkinter and sqlite3 ship with Python)
    pip install bleak                # Bluetooth LE
    pip install openant              # ANT+ (needs an ANT+ USB stick)

Run
---
    python trackr_app.py                              # open the app
    python trackr_app.py --source sim                 # start with the simulator selected
    python trackr_app.py --db D:/data/trackr.db       # use another database file
    python trackr_app.py --config coach_athlete2.json # use another config file

Database command line (same commands as the old trackr_db.py, behind the word "db"):
    python trackr_app.py db import trackr_sessions/
    python trackr_app.py db athlete "Theerawat Ramchuen" --rest-hr 60 --max-hr 165
    python trackr_app.py db recalc
    python trackr_app.py db hrr
    python trackr_app.py db fitness --days 28
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import csv
import glob
import hashlib
import io
import json
import math
import os
import queue
import random
import re
import sqlite3
import statistics
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import AsyncIterator, Callable, Deque, Iterable, List, Optional

# ==========================================================================
# Session database: profile, metrics, import, reports (no GUI)
# ==========================================================================
SCHEMA_VERSION = 3          # 3: v_weekly groups by Monday-based week (views are rebuilt)
DEFAULT_DB = "trackr.db"
APP_CONFIG = os.path.join(os.path.expanduser("~"), ".trackr_hr", "config.json")

# Same rules as trackr_hr.py so the numbers match the app
ZONE_THRESHOLDS = (0.6, 0.7, 0.8, 0.9)        # heart-rate-reserve fraction for Z2..Z5
MAX_DT_S = 5.0                                # longer gaps count as 5 s (as in the app)
GAP_S = 5.0                                   # a gap longer than this is "no signal"
UNIT_TOL = 0.008                              # R-R unit check tolerance (0.8 %)

# Heart rate recovery (HRR60) test rules
HRR_PEAK_FRAC = 0.8          # peak must reach Zone 4 (80 % of heart rate reserve)
HRR_EFFORT_FRAC = 0.7        # the 2 minutes before the peak must average Zone 3 or more
HRR_EFFORT_S = 120
HRR_DROP30_MIN = 5           # HR must fall >= 5 bpm in the first 30 s, and keep falling to 60 s
HRR_DROP120_MIN = 2          # ... and, if recorded, fall >= 2 bpm more between 60 and 120 s
HRR_LOCAL_S = 60             # a peak is the highest point within +/- 60 s
HRR_PLATEAU_BPM = 2          # recovery is measured from the end of the peak plateau

REQUIRED_COLUMNS = {"time", "elapsed_s", "hr_filtered", "hr_device"}
SAMPLE_COLUMNS = ["time", "elapsed_s", "hr_filtered", "hr_device", "confidence", "rmssd_ms",
                  "zone", "trimp", "kcal", "rr_accepted_ms", "rr_rejected", "contact",
                  "rr_received_ms", "rr_status", "rr_scale"]

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS athletes (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE COLLATE NOCASE,
    age         INTEGER,
    sex         TEXT CHECK (sex IN ('m', 'f')),
    weight_kg   REAL,
    rest_hr     INTEGER,
    max_hr      INTEGER,               -- NULL = estimated from age (Tanaka)
    updated_at  TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
    id              INTEGER PRIMARY KEY,
    athlete_id      INTEGER REFERENCES athletes(id) ON DELETE SET NULL,
    source_file     TEXT NOT NULL,      -- file name as imported
    file_sha256     TEXT NOT NULL UNIQUE,
    start_time      TEXT NOT NULL,      -- local time, ISO 8601
    end_time        TEXT NOT NULL,
    session_date    TEXT NOT NULL,      -- YYYY-MM-DD (local)
    duration_s      REAL NOT NULL,      -- active training time (pauses excluded)
    samples         INTEGER NOT NULL,
    hr_source       TEXT NOT NULL,      -- 'app' (filtered HR) or 'strap' (strap HR used)
    rr_status       TEXT,               -- ok / synthetic / no_rr / checking / unknown
    rr_scale        REAL,               -- 1.0 or 1.024 (strap sent milliseconds)
    corrected       INTEGER NOT NULL DEFAULT 0,  -- 1 = old file corrected on import
    avg_hr          REAL,
    max_hr_reached  REAL,
    min_hr          REAL,
    trimp           REAL,
    kcal            REAL,
    z1_s REAL, z2_s REAL, z3_s REAL, z4_s REAL, z5_s REAL,
    peak_elapsed_s  REAL,               -- time of the peak used for HRR60
    hrr60_bpm       REAL,               -- HR drop 60 s after that peak (NULL if not measurable)
    hrr_peak_hr     REAL,               -- peak HR (10-sample average) the drop is measured from
    hrr_valid       INTEGER,            -- 1 = valid recovery test, 0 = not, NULL = no profile
    hrr_note        TEXT,               -- why it is not a valid test
    gaps            INTEGER,            -- number of data gaps > {GAP_S:g} s
    gap_s           REAL,               -- total seconds without data
    avg_confidence  REAL,
    -- profile used for the metrics above (snapshot)
    profile_rest_hr INTEGER,
    profile_max_hr  INTEGER,
    profile_age     INTEGER,
    profile_weight  REAL,
    profile_sex     TEXT,
    metrics_source  TEXT NOT NULL,      -- 'profile' (recalculated) or 'csv' (as recorded by app)
    notes           TEXT,
    imported_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_athlete_date ON sessions(athlete_id, session_date);

CREATE TABLE IF NOT EXISTS samples (
    session_id      INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    seq             INTEGER NOT NULL,
    time            TEXT,
    elapsed_s       REAL NOT NULL,
    hr              REAL,               -- heart rate used for all metrics
    hr_filtered     REAL,
    hr_device       INTEGER,
    confidence      REAL,
    rmssd_ms        REAL,               -- NULL when not valid
    zone            INTEGER,            -- zone of hr with the session's profile
    rr_accepted_ms  TEXT,
    rr_rejected     INTEGER,
    contact         INTEGER,            -- 1 / 0 / NULL
    rr_received_ms  TEXT,
    PRIMARY KEY (session_id, seq)
) WITHOUT ROWID;

CREATE VIEW IF NOT EXISTS v_sessions AS
SELECT s.id, a.name AS athlete, s.session_date, s.start_time, s.end_time,
       ROUND(s.duration_s / 60.0, 1) AS minutes, ROUND(s.avg_hr) AS avg_hr,
       ROUND(s.max_hr_reached) AS max_hr, ROUND(s.trimp, 1) AS trimp, ROUND(s.kcal) AS kcal,
       ROUND(100.0 * s.z1_s / NULLIF(s.z1_s + s.z2_s + s.z3_s + s.z4_s + s.z5_s, 0)) AS z1_pct,
       ROUND(100.0 * s.z2_s / NULLIF(s.z1_s + s.z2_s + s.z3_s + s.z4_s + s.z5_s, 0)) AS z2_pct,
       ROUND(100.0 * s.z3_s / NULLIF(s.z1_s + s.z2_s + s.z3_s + s.z4_s + s.z5_s, 0)) AS z3_pct,
       ROUND(100.0 * s.z4_s / NULLIF(s.z1_s + s.z2_s + s.z3_s + s.z4_s + s.z5_s, 0)) AS z4_pct,
       ROUND(100.0 * s.z5_s / NULLIF(s.z1_s + s.z2_s + s.z3_s + s.z4_s + s.z5_s, 0)) AS z5_pct,
       s.hrr60_bpm, ROUND(s.hrr_peak_hr) AS hrr_peak_hr, s.hrr_valid, s.hrr_note,
       s.gaps, ROUND(s.gap_s) AS gap_s, s.hr_source, s.corrected, s.metrics_source,
       s.source_file
FROM sessions s LEFT JOIN athletes a ON a.id = s.athlete_id;

CREATE VIEW IF NOT EXISTS v_weekly AS
SELECT a.name AS athlete,
       date(s.session_date, '-6 days', 'weekday 1') AS week,   -- Monday of the week (safe across years)
       MIN(s.session_date) AS first_day,
       COUNT(*) AS sessions,
       ROUND(SUM(s.duration_s) / 60.0) AS minutes,
       ROUND(SUM(s.trimp), 1) AS trimp,
       ROUND(SUM(s.kcal)) AS kcal,
       ROUND(SUM(s.avg_hr * s.duration_s) / NULLIF(SUM(CASE WHEN s.avg_hr IS NOT NULL THEN s.duration_s END), 0))
           AS avg_hr,
       ROUND(MAX(s.max_hr_reached)) AS max_hr,
       ROUND(100.0 * SUM(s.z1_s + s.z2_s) / NULLIF(SUM(s.z1_s + s.z2_s + s.z3_s + s.z4_s + s.z5_s), 0))
           AS easy_pct,                -- Z1 + Z2 share (aim ~80 %)
       ROUND(100.0 * SUM(s.z4_s + s.z5_s) / NULLIF(SUM(s.z1_s + s.z2_s + s.z3_s + s.z4_s + s.z5_s), 0))
           AS hard_pct,
       -- heart rate recovery: valid recovery tests only
       ROUND(AVG(CASE WHEN s.hrr_valid = 1 THEN s.hrr60_bpm END), 1) AS avg_hrr60,
       ROUND(AVG(CASE WHEN s.hrr_valid = 1 THEN s.hrr_peak_hr END)) AS avg_hrr_peak,
       SUM(CASE WHEN s.hrr_valid = 1 THEN 1 ELSE 0 END) AS hrr_tests
FROM sessions s LEFT JOIN athletes a ON a.id = s.athlete_id
GROUP BY a.name, week;
"""


# ==========================================================================
# Athlete profile and metrics (same formulas as trackr_hr.py)
# ==========================================================================
@dataclass
class Profile:
    age: Optional[int] = None
    sex: Optional[str] = None
    weight_kg: Optional[float] = None
    rest_hr: Optional[int] = None
    max_hr: Optional[int] = None

    @property
    def complete(self) -> bool:
        return None not in (self.age, self.sex, self.weight_kg, self.rest_hr)

    @property
    def effective_max(self) -> int:
        return self.max_hr or round(208 - 0.7 * (self.age or 30))   # Tanaka

    def describe(self) -> str:
        if not self.complete:
            return "incomplete profile"
        mx = f"{self.max_hr}" if self.max_hr else f"{self.effective_max} (est.)"
        return (f"age {self.age}, {'male' if self.sex == 'm' else 'female'}, {self.weight_kg:g} kg, "
                f"rest HR {self.rest_hr}, max HR {mx}")


def zone_of(hr: float, p: Profile) -> int:
    frac = (hr - p.rest_hr) / max(1, p.effective_max - p.rest_hr)
    return 1 + sum(frac >= t for t in ZONE_THRESHOLDS)


def compute_metrics(elapsed: List[float], hr: List[float], p: Optional[Profile]) -> dict:
    """Summary metrics from a heart rate series. Zones/TRIMP/kcal need a complete profile."""
    valid = [h for h in hr if h and h > 0]
    m = dict(avg_hr=statistics.mean(valid) if valid else None,
             max_hr_reached=max(valid) if valid else None,
             min_hr=min(valid) if valid else None)

    gaps, gap_s = 0, 0.0
    for a, b in zip(elapsed, elapsed[1:]):
        if b - a > GAP_S:
            gaps += 1
            gap_s += b - a
    m.update(gaps=gaps, gap_s=gap_s)

    has_zones = p is not None and p.rest_hr is not None and (p.max_hr or p.age)
    m.update(compute_hrr(elapsed, hr, p.rest_hr if has_zones else None,
                         p.effective_max if has_zones else None))

    if p and p.complete:
        zt = [0.0] * 5
        trimp = kcal = 0.0
        b = 1.92 if p.sex == "m" else 1.67
        for i in range(1, len(elapsed)):
            h = hr[i]
            dt = min(MAX_DT_S, elapsed[i] - elapsed[i - 1])
            if not h or h <= 0 or dt <= 0:
                continue
            zt[zone_of(h, p) - 1] += dt
            frac = max(0.0, (h - p.rest_hr) / max(1, p.effective_max - p.rest_hr))
            trimp += dt / 60 * frac * 0.64 * math.exp(b * frac)
            if p.sex == "m":       # Keytel et al. (2005)
                kpm = (-55.0969 + 0.6309 * h + 0.1988 * p.weight_kg + 0.2017 * p.age) / 4.184
            else:
                kpm = (-20.4022 + 0.4472 * h - 0.1263 * p.weight_kg + 0.074 * p.age) / 4.184
            kcal += max(0.0, kpm) * dt / 60
        m.update(trimp=trimp, kcal=kcal, **{f"z{i + 1}_s": zt[i] for i in range(5)},
                 metrics_source="profile")
    return m


def compute_hrr(elapsed: List[float], hr: List[Optional[float]],
                rest_hr: Optional[float], max_hr: Optional[float]) -> dict:
    """
    Heart rate recovery: HR drop in the 60 s after a peak (peaks use a 10-sample average
    so single spikes are ignored). When HR holds flat at the top of an effort, the drop is
    measured from the end of that plateau (within 2 bpm of the peak), where recovery starts.

    A peak counts as a valid recovery test when
      1. it reaches Zone 4 (80 % of heart rate reserve),
      2. the 2 minutes before it average Zone 3 or more (a sustained hard effort), and
      3. HR falls at least 5 bpm in the first 30 s and keeps falling to 60 s, and (if the
         second minute was recorded) still falls between 60 and 120 s - a real cool-down,
    with no signal gap in between. Every peak in the session is checked, and the highest
    valid one is used, so a hard final effort with a cool-down counts even when the
    session's overall maximum came earlier. If none is valid, the session's highest peak
    is reported with hrr_valid = 0 and the reason in hrr_note.
    """
    out = dict(peak_elapsed_s=None, hrr60_bpm=None, hrr_peak_hr=None, hrr_valid=None, hrr_note=None)
    sm = rolling_mean(hr, 10)
    n = len(sm)
    if n < 2 or max(sm) <= 0:
        return out

    def idx_at(t: float, start: int) -> Optional[int]:
        k = start
        while k < n and elapsed[k] < t:
            k += 1
        return k if k < n and elapsed[k] - t <= 3 else None

    def no_gap(i: int, j: int) -> bool:
        return all(elapsed[k + 1] - elapsed[k] <= GAP_S for k in range(i, j))

    def effort_end(ip: int) -> int:
        """Move from a peak to the end of its plateau (HR within 2 bpm of the peak), where
        recovery really starts - HR often holds flat during a 2-3 minute hard effort."""
        k = ip
        while k + 1 < n and sm[k + 1] >= sm[ip] - HRR_PLATEAU_BPM and \
                elapsed[k + 1] - elapsed[ip] <= 180 and elapsed[k + 1] - elapsed[k] <= GAP_S:
            k += 1
        return k

    def evaluate(ip: int) -> Optional[tuple[float, Optional[int], Optional[str]]]:
        """(drop, valid, reason) or None if the 60 s after the peak were not recorded."""
        j60 = idx_at(elapsed[ip] + 60, ip)
        if j60 is None or not no_gap(ip, j60):
            return None
        drop = round(sm[ip] - sm[j60], 1)
        if rest_hr is None or max_hr is None:
            return drop, None, "no athlete profile, so the test rules cannot be checked"
        reserve = max(1.0, max_hr - rest_hr)
        if sm[ip] < rest_hr + HRR_PEAK_FRAC * reserve:
            return drop, 0, f"peak {sm[ip]:.0f} bpm is below Zone 4 ({rest_hr + HRR_PEAK_FRAC * reserve:.0f})"
        i0 = idx_at(elapsed[ip] - HRR_EFFORT_S, 0) if elapsed[ip] >= HRR_EFFORT_S else None
        effort = [h for h in hr[i0:ip + 1] if h and h > 0] if i0 is not None else []
        if i0 is None or not no_gap(i0, ip) or not effort or \
                statistics.mean(effort) < rest_hr + HRR_EFFORT_FRAC * reserve:
            return drop, 0, "no sustained hard effort (2 min in Zone 3+) before the peak"
        j30 = idx_at(elapsed[ip] + 30, ip)
        if j30 is None or sm[ip] - sm[j30] < HRR_DROP30_MIN or sm[j60] >= sm[j30]:
            return drop, 0, "heart rate did not keep falling after the peak (still exercising)"
        # if the second minute was recorded, HR must still be falling (not settling at a tempo)
        j120 = idx_at(elapsed[ip] + 120, j60)
        if j120 is not None and no_gap(j60, j120) and sm[j120] > sm[j60] - HRR_DROP120_MIN:
            return drop, 0, "heart rate levelled off after 1 minute (eased to a steady pace, not a cool-down)"
        return drop, 1, None

    # candidate peaks: highest point within +/- 60 s
    cands = []
    lo = hi = 0
    for i in range(n):
        while elapsed[lo] < elapsed[i] - HRR_LOCAL_S:
            lo += 1
        while hi + 1 < n and elapsed[hi + 1] <= elapsed[i] + HRR_LOCAL_S:
            hi += 1
        if sm[i] > 0 and sm[i] >= max(sm[lo:hi + 1]) and (not cands or elapsed[i] - elapsed[cands[-1]] > HRR_LOCAL_S):
            cands.append(i)

    cands = sorted({effort_end(i) for i in cands})
    best = None                               # highest valid test
    for ip in cands:
        r = evaluate(ip)
        if r and r[1] == 1 and (best is None or sm[ip] >= sm[best[0]]):
            best = (ip, r)
    if best is None:                          # report the overall peak, with the reason
        ip = effort_end(max(range(n), key=lambda i: sm[i]))
        r = evaluate(ip)
        if r is None:
            r = (None, 0 if rest_hr is not None else None,
                 "the 60 s after the peak were not recorded (session ended or signal lost)")
        best = (ip, r)
    ip, (drop, valid, note) = best
    out.update(peak_elapsed_s=elapsed[ip], hrr60_bpm=drop, hrr_peak_hr=round(sm[ip], 1),
               hrr_valid=valid, hrr_note=note)
    return out


def rolling_mean(xs: List[Optional[float]], n: int) -> List[float]:
    """Trailing average over the last n valid values (0 where there is none yet)."""
    out: List[float] = []
    window: List[Optional[float]] = []
    for x in xs:
        window.append(x if x and x > 0 else None)
        if len(window) > n:
            window.pop(0)
        good = [v for v in window if v is not None]
        out.append(sum(good) / len(good) if good else 0.0)
    return out


# ==========================================================================
# CSV reading and R-R data check for old files
# ==========================================================================
def fnum(v: Optional[str]) -> Optional[float]:
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        return None


def check_old_rr(rows: List[dict]) -> tuple[float, str]:
    """For files recorded before the app's R-R check: returns (rr_scale, rr_status)."""
    ratios, vals = [], []
    for r in rows:
        rr = [float(x) for x in (r.get("rr_accepted_ms") or "").split() if x]
        dev = fnum(r.get("hr_device"))
        vals.extend(rr)
        if rr and dev and dev > 0:
            ratios.append((60000.0 / statistics.median(rr)) / dev)
    if len(ratios) < 30:
        return 1.0, "no_rr" if not vals else "unknown"
    med = statistics.median(ratios)
    scale = 1.024 if abs(med - 1.024) < UNIT_TOL else 1.0
    repeat = sum(a == b for a, b in zip(vals, vals[1:])) / max(1, len(vals) - 1)
    return scale, "synthetic" if repeat > 0.5 else "ok"


def parse_name(path: str) -> tuple[Optional[datetime], str]:
    m = re.match(r"session_(\d{8}_\d{6})(?:_(.+))?$", os.path.splitext(os.path.basename(path))[0])
    if not m:
        return None, ""
    try:
        start = datetime.strptime(m.group(1), "%Y%m%d_%H%M%S")
    except ValueError:
        start = None
    return start, (m.group(2) or "").replace("_", " ").strip()


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ==========================================================================
# Database
# ==========================================================================
def connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    ver = con.execute("PRAGMA user_version").fetchone()[0]
    if ver > SCHEMA_VERSION:
        sys.exit(f"{path} was created by a newer version of trackr_db.py (schema {ver}).")
    existing = ver < SCHEMA_VERSION and con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sessions'").fetchone()
    if existing:                              # older database: add columns, rebuild the views
        if ver < 2:                           # schema 1 -> 2: HRR test columns
            have = {r["name"] for r in con.execute("PRAGMA table_info(sessions)")}
            for col, typ in (("hrr_peak_hr", "REAL"), ("hrr_valid", "INTEGER"), ("hrr_note", "TEXT")):
                if col not in have:
                    con.execute(f"ALTER TABLE sessions ADD COLUMN {col} {typ}")
        con.execute("DROP VIEW IF EXISTS v_sessions")
        con.execute("DROP VIEW IF EXISTS v_weekly")
    con.executescript(SCHEMA)
    if existing:
        if ver < 2:
            done = refresh_hrr(con)
            print(f"Database upgraded to schema {SCHEMA_VERSION}: heart rate recovery re-checked "
                  f"for {done} session(s).")
        else:
            print(f"Database upgraded to schema {SCHEMA_VERSION}: weekly view rebuilt.")
    con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    con.commit()
    return con


def refresh_hrr(con: sqlite3.Connection) -> int:
    """Re-evaluate HRR60 for all sessions from their stored samples."""
    done = 0
    for s in con.execute("SELECT s.id, s.profile_rest_hr, s.profile_max_hr, a.age, a.rest_hr, a.max_hr "
                         "FROM sessions s LEFT JOIN athletes a ON a.id = s.athlete_id").fetchall():
        pts = con.execute("SELECT elapsed_s, hr FROM samples WHERE session_id = ? ORDER BY seq",
                          (s["id"],)).fetchall()
        if not pts:
            continue
        rest, mx = s["profile_rest_hr"], s["profile_max_hr"]
        if rest is None and s["rest_hr"] is not None and (s["max_hr"] or s["age"]):
            rest = s["rest_hr"]
            mx = s["max_hr"] or round(208 - 0.7 * s["age"])
        h = compute_hrr([r["elapsed_s"] for r in pts], [r["hr"] for r in pts], rest, mx)
        con.execute("UPDATE sessions SET peak_elapsed_s=?, hrr60_bpm=?, hrr_peak_hr=?, hrr_valid=?, "
                    "hrr_note=? WHERE id=?", (h["peak_elapsed_s"], h["hrr60_bpm"], h["hrr_peak_hr"],
                                              h["hrr_valid"], h["hrr_note"], s["id"]))
        done += 1
    return done


def app_config_profile(name: str, path: Optional[str] = None) -> Optional[Profile]:
    """Profile from the TRACKR app's saved config, if it belongs to this athlete."""
    path = path or APP_CONFIG
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except Exception:
        return None
    if not isinstance(cfg, dict) or (cfg.get("name") or "").strip().lower() != name.strip().lower():
        return None
    age = cfg.get("age")
    try:                                      # newer app versions store a birth date; age follows from it
        b = date.fromisoformat(cfg["birth_date"]) if cfg.get("birth_date") else None
        if b:
            today = date.today()
            age = today.year - b.year - ((today.month, today.day) < (b.month, b.day))
    except (ValueError, TypeError):
        pass
    return Profile(age, cfg.get("sex"), cfg.get("weight"), cfg.get("rest_hr"), cfg.get("max_hr"))


def get_athlete(con: sqlite3.Connection, name: str, create: bool = True) -> Optional[sqlite3.Row]:
    row = con.execute("SELECT * FROM athletes WHERE name = ?", (name,)).fetchone()
    if row is None and create:
        con.execute("INSERT INTO athletes(name, updated_at) VALUES (?, ?)", (name, now()))
        row = con.execute("SELECT * FROM athletes WHERE name = ?", (name,)).fetchone()
    return row


def athlete_profile(con: sqlite3.Connection, ath: sqlite3.Row) -> Profile:
    p = Profile(ath["age"], ath["sex"], ath["weight_kg"], ath["rest_hr"], ath["max_hr"])
    if not p.complete:                         # fill from the app's config if it is the same athlete
        cfg = app_config_profile(ath["name"])
        if cfg and cfg.complete:
            # values already set in the database win; the app's config only fills what is missing
            merged = Profile(*(own if own is not None else new for own, new in (
                (p.age, cfg.age), (p.sex, cfg.sex), (p.weight_kg, cfg.weight_kg),
                (p.rest_hr, cfg.rest_hr), (p.max_hr, cfg.max_hr))))
            if profile_problem(merged) is None:
                set_profile(con, ath["id"], merged)
                print(f"  profile for {ath['name']} taken from the app's saved config: {merged.describe()}")
                p = merged
    return p


def profile_problem(p: Profile) -> Optional[str]:
    """Why a profile cannot be used for heart rate reserve zones (None if fine)."""
    if p.rest_hr is not None and (p.max_hr or p.age) and p.rest_hr >= p.effective_max:
        return f"resting HR ({p.rest_hr}) must be lower than max HR ({p.effective_max})"
    return None


def set_profile(con: sqlite3.Connection, athlete_id: int, p: Profile) -> None:
    con.execute("UPDATE athletes SET age=?, sex=?, weight_kg=?, rest_hr=?, max_hr=?, updated_at=? "
                "WHERE id=?", (p.age, p.sex, p.weight_kg, p.rest_hr, p.max_hr, now(), athlete_id))


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def import_file(con: sqlite3.Connection, path: str, athlete_name: Optional[str],
                force: bool, keep_samples: bool) -> str:
    """Import one CSV. Returns a one-line result."""
    name = os.path.basename(path)
    digest = sha256(path)
    old = con.execute("SELECT id FROM sessions WHERE file_sha256 = ?", (digest,)).fetchone()
    if old and not force:
        return f"skip   {name}: already imported (session {old['id']})"

    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        cols = set(reader.fieldnames or [])
        if not REQUIRED_COLUMNS <= cols:
            return f"error  {name}: not a TRACKR session file (missing {', '.join(sorted(REQUIRED_COLUMNS - cols))})"
        rows = [r for r in reader if fnum(r.get("elapsed_s")) is not None]
    if len(rows) < 2:
        return f"error  {name}: no heart rate data"

    file_start, file_athlete = parse_name(path)
    athlete = (athlete_name or file_athlete or "Unknown").strip()
    if not old and file_start:
        # a changed copy of a session already in the database replaces it
        old = con.execute("SELECT id FROM sessions WHERE source_file = ? AND start_time = ?",
                          (name, file_start.isoformat(timespec="seconds"))).fetchone()

    # --- which heart rate to trust
    new_format = "rr_status" in cols
    notes = []
    if new_format:
        statuses = [r["rr_status"] for r in rows if r.get("rr_status")]
        rr_status = statuses[-1] if statuses else "unknown"
        rr_scale = fnum(rows[-1].get("rr_scale")) or 1.0
        hr_source, corrected = "app", 0
        hr = [fnum(r["hr_filtered"]) for r in rows]
    else:
        rr_scale, rr_status = check_old_rr(rows)
        if rr_scale != 1.0 or rr_status == "synthetic":
            hr_source, corrected = "strap", 1
            hr = [fnum(r["hr_device"]) for r in rows]
            why = []
            if rr_scale != 1.0:
                why.append("R-R sent in milliseconds")
            if rr_status == "synthetic":
                why.append("R-R not beat-to-beat")
            notes.append("Recorded before the app's R-R check (" + ", ".join(why) +
                         "); heart rate taken from the strap.")
        else:
            hr_source, corrected = "app", 0
            hr = [fnum(r["hr_filtered"]) for r in rows]
    elapsed = [fnum(r["elapsed_s"]) for r in rows]
    if not any(h and h > 0 for h in hr):
        return f"error  {name}: no valid heart rate values"

    # --- times
    def ts(r):
        try:
            return datetime.fromisoformat(r["time"])
        except (ValueError, TypeError):
            return None
    t_first, t_last = ts(rows[0]), ts(rows[-1])
    start = file_start or t_first
    end = t_last or (start + timedelta(seconds=elapsed[-1]) if start else None)
    if start is None or end is None:
        return f"error  {name}: no valid timestamps"

    # --- metrics
    con.execute("SAVEPOINT imp")
    try:
        ath = get_athlete(con, athlete)
        prof = athlete_profile(con, ath)
        m = compute_metrics(elapsed, hr, prof if prof.complete else None)
        if "trimp" not in m:                  # no profile: keep what the app recorded
            m.update(metrics_from_csv(rows, elapsed))
            if corrected:
                notes.append("Zones/TRIMP/kcal are the app's original values (HR ~3 bpm high); "
                             "set the athlete profile and run recalc.")
        conf = [fnum(r.get("confidence")) for r in rows if fnum(r.get("confidence")) is not None]
        if old:
            con.execute("DELETE FROM sessions WHERE id = ?", (old["id"],))
        cur = con.execute(
            """INSERT INTO sessions (id, athlete_id, source_file, file_sha256, start_time, end_time,
               session_date, duration_s, samples, hr_source, rr_status, rr_scale, corrected,
               avg_hr, max_hr_reached, min_hr, trimp, kcal, z1_s, z2_s, z3_s, z4_s, z5_s,
               peak_elapsed_s, hrr60_bpm, hrr_peak_hr, hrr_valid, hrr_note, gaps, gap_s,
               avg_confidence, profile_rest_hr, profile_max_hr, profile_age, profile_weight,
               profile_sex, metrics_source, notes, imported_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (old["id"] if old else None, ath["id"], name, digest, start.isoformat(timespec="seconds"),
             end.isoformat(timespec="seconds"), start.date().isoformat(), elapsed[-1], len(rows),
             hr_source, rr_status, rr_scale, corrected, m["avg_hr"], m["max_hr_reached"], m["min_hr"],
             m.get("trimp"), m.get("kcal"), *[m.get(f"z{i}_s") for i in range(1, 6)],
             m["peak_elapsed_s"], m["hrr60_bpm"], m["hrr_peak_hr"], m["hrr_valid"], m["hrr_note"],
             m["gaps"], m["gap_s"],
             statistics.mean(conf) if conf else None,
             prof.rest_hr if m["metrics_source"] == "profile" else None,
             prof.effective_max if m["metrics_source"] == "profile" else None,
             prof.age if m["metrics_source"] == "profile" else None,
             prof.weight_kg if m["metrics_source"] == "profile" else None,
             prof.sex if m["metrics_source"] == "profile" else None,
             m["metrics_source"], " ".join(notes) or None, now()))
        sid = cur.lastrowid
        if keep_samples:
            con.executemany(
                """INSERT INTO samples (session_id, seq, time, elapsed_s, hr, hr_filtered, hr_device,
                   confidence, rmssd_ms, zone, rr_accepted_ms, rr_rejected, contact, rr_received_ms)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ((sid, i, r.get("time"), elapsed[i], hr[i], fnum(r.get("hr_filtered")),
                  int(fnum(r["hr_device"]) or 0), fnum(r.get("confidence")),
                  None if corrected else fnum(r.get("rmssd_ms")),
                  zone_of(hr[i], prof) if prof.complete and hr[i] else int(fnum(r.get("zone")) or 0) or None,
                  r.get("rr_accepted_ms") or None, int(fnum(r.get("rr_rejected")) or 0),
                  {"True": 1, "False": 0}.get(r.get("contact") or ""), r.get("rr_received_ms") or None)
                 for i, r in enumerate(rows)))
        con.execute("RELEASE imp")
    except Exception:
        con.execute("ROLLBACK TO imp")
        con.execute("RELEASE imp")
        raise
    flag = " [corrected: HR from strap]" if corrected else ""
    tr = f"TRIMP {m['trimp']:.1f}" if m.get("trimp") is not None else "TRIMP -"
    if m["hrr_valid"] == 1:
        tr += f", HRR60 {m['hrr60_bpm']:.0f} from {m['hrr_peak_hr']:.0f}"
    return (f"{'update' if old else 'import'} {name}: session {sid}, {athlete}, "
            f"{elapsed[-1] / 60:.0f} min, avg {m['avg_hr']:.0f} / peak {m['max_hr_reached']:.0f} bpm, "
            f"{tr}{flag}")


def metrics_from_csv(rows: List[dict], elapsed: List[float]) -> dict:
    """Zones/TRIMP/kcal as recorded by the app (used when no profile is known)."""
    zt = [0.0] * 5
    for i in range(1, len(rows)):
        z = int(fnum(rows[i].get("zone")) or 0)
        if 1 <= z <= 5:
            zt[z - 1] += min(MAX_DT_S, elapsed[i] - elapsed[i - 1])
    return dict(trimp=fnum(rows[-1].get("trimp")), kcal=fnum(rows[-1].get("kcal")),
                **{f"z{i + 1}_s": zt[i] for i in range(5)}, metrics_source="csv")


def find_csvs(paths: Iterable[str]) -> List[str]:
    out = []
    for p in paths:
        if os.path.isdir(p):
            out += sorted(glob.glob(os.path.join(p, "**", "session_*.csv"), recursive=True))
        elif any(ch in p for ch in "*?["):
            out += sorted(glob.glob(p))
        else:
            out.append(p)
    return out


def recalc(con: sqlite3.Connection, athlete: Optional[str]) -> None:
    q = "SELECT s.id, s.source_file, s.notes, a.id AS aid FROM sessions s JOIN athletes a ON a.id = s.athlete_id"
    args: tuple = ()
    if athlete:
        q += " WHERE a.name = ?"
        args = (athlete,)
    done = 0
    for s in con.execute(q, args).fetchall():
        ath = con.execute("SELECT * FROM athletes WHERE id = ?", (s["aid"],)).fetchone()
        p = athlete_profile(con, ath)
        if not p.complete:
            print(f"  skip session {s['id']} ({ath['name']}): profile incomplete")
            continue
        problem = profile_problem(p)
        if problem:
            print(f"  skip session {s['id']} ({ath['name']}): {problem}")
            continue
        pts = con.execute("SELECT seq, elapsed_s, hr FROM samples WHERE session_id = ? ORDER BY seq",
                          (s["id"],)).fetchall()
        if not pts:
            print(f"  skip session {s['id']}: imported without samples")
            continue
        el, hr = [r["elapsed_s"] for r in pts], [r["hr"] for r in pts]
        m = compute_metrics(el, hr, p)
        # the "run recalc" hint is obsolete once the profile has been applied
        notes = " ".join(x for x in re.split(r"(?<=\.)\s+", s["notes"] or "")
                         if x and not x.startswith("Zones/TRIMP/kcal are the app's original values")
                         and not x.startswith("set the athlete profile and run recalc")) or None
        con.execute("""UPDATE sessions SET trimp=?, kcal=?, z1_s=?, z2_s=?, z3_s=?, z4_s=?, z5_s=?,
                       peak_elapsed_s=?, hrr60_bpm=?, hrr_peak_hr=?, hrr_valid=?, hrr_note=?,
                       profile_rest_hr=?, profile_max_hr=?, profile_age=?, profile_weight=?,
                       profile_sex=?, metrics_source='profile', notes=? WHERE id=?""",
                    (m["trimp"], m["kcal"], *[m[f"z{i}_s"] for i in range(1, 6)],
                     m["peak_elapsed_s"], m["hrr60_bpm"], m["hrr_peak_hr"], m["hrr_valid"], m["hrr_note"],
                     p.rest_hr, p.effective_max, p.age, p.weight_kg, p.sex, notes, s["id"]))
        con.executemany("UPDATE samples SET zone=? WHERE session_id=? AND seq=?",
                        ((zone_of(r["hr"], p) if r["hr"] else None, s["id"], r["seq"]) for r in pts))
        done += 1
    print(f"Recalculated {done} session(s).")


# ==========================================================================
# Reports
# ==========================================================================
def print_table(rows: List[sqlite3.Row], cols: List[tuple[str, str]]) -> None:
    if not rows:
        print("(no sessions)")
        return
    data = [[("" if r[k] is None else str(r[k])) for k, _ in cols] for r in rows]
    w = [max(len(h), *(len(d[i]) for d in data)) for i, (_, h) in enumerate(cols)]
    print("  ".join(h.ljust(w[i]) for i, (_, h) in enumerate(cols)))
    print("  ".join("-" * x for x in w))
    for d in data:
        print("  ".join(v.rjust(w[i]) if v.replace(".", "").replace("-", "").isdigit() else v.ljust(w[i])
                        for i, v in enumerate(d)))


def where_athlete(athlete: Optional[str]) -> tuple[str, tuple]:
    return (" WHERE athlete = ?", (athlete,)) if athlete else ("", ())


def hrr_text(r) -> str:
    """HRR60 for tables: the value for a valid test, '-' otherwise."""
    return f"{r['hrr60_bpm']:.0f}" if r["hrr_valid"] == 1 and r["hrr60_bpm"] is not None else "-"


def cmd_list(con, a) -> None:
    w, args = where_athlete(a.athlete)
    rows = [dict(r, hrr=hrr_text(r)) for r in
            con.execute(f"SELECT * FROM v_sessions{w} ORDER BY start_time", args).fetchall()]
    print_table(rows, [("id", "id"), ("athlete", "athlete"), ("start_time", "start"), ("minutes", "min"),
                       ("avg_hr", "avg"), ("max_hr", "max"), ("trimp", "TRIMP"), ("kcal", "kcal"),
                       ("z1_pct", "Z1%"), ("z2_pct", "Z2%"), ("z3_pct", "Z3%"), ("z4_pct", "Z4%"),
                       ("z5_pct", "Z5%"), ("hrr", "HRR60"), ("gaps", "gaps"),
                       ("corrected", "corr"), ("metrics_source", "metrics")])
    print("\nHRR60 is shown only for valid recovery tests; run 'hrr' for details.")


def cmd_hrr(con, a) -> None:
    """Every session's heart rate recovery with its peak and whether it is a valid test."""
    w, args = where_athlete(a.athlete)
    rows = []
    for r in con.execute(f"SELECT * FROM v_sessions{w} ORDER BY start_time", args).fetchall():
        if a.valid and r["hrr_valid"] != 1:
            continue
        rows.append(dict(r, test={1: "yes", 0: "no"}.get(r["hrr_valid"], "?"),
                         peak="" if r["hrr_peak_hr"] is None else f"{r['hrr_peak_hr']:.0f}",
                         drop="" if r["hrr60_bpm"] is None else f"{r['hrr60_bpm']:.0f}",
                         after="" if r["hrr60_bpm"] is None or r["hrr_peak_hr"] is None
                         else f"{r['hrr_peak_hr'] - r['hrr60_bpm']:.0f}",
                         why=r["hrr_note"] or ""))
    print_table(rows, [("id", "id"), ("athlete", "athlete"), ("start_time", "start"), ("test", "test"),
                       ("peak", "peak HR"), ("after", "HR +60s"), ("drop", "HRR60"), ("why", "note")])
    valid = [r for r in rows if r["test"] == "yes"]
    if valid:
        print(f"\n{len(valid)} valid recovery test(s). Compare HRR60 between tests with a similar peak HR: "
              "at the same peak, a larger drop means better recovery.")
    else:
        print("\nNo valid recovery tests yet. To make one: finish with 2-3 minutes of hard effort "
              "(Zone 4+), then walk slowly or stand for at least 1 minute while still recording.")


def cmd_weekly(con, a) -> None:
    w, args = where_athlete(a.athlete)
    rows = con.execute(f"SELECT * FROM v_weekly{w} ORDER BY athlete, week", args).fetchall()
    print_table(rows, [("athlete", "athlete"), ("week", "week"), ("sessions", "sessions"),
                       ("minutes", "min"), ("trimp", "TRIMP"), ("kcal", "kcal"), ("avg_hr", "avg HR"),
                       ("max_hr", "max HR"), ("easy_pct", "Z1-2 %"), ("hard_pct", "Z4-5 %"),
                       ("hrr_tests", "HRR tests"), ("avg_hrr_peak", "HRR peak"), ("avg_hrr60", "HRR60")])
    print("\nHRR60 = average of valid recovery tests only (HRR peak = their average peak HR).")


def fitness_series(con, athlete_id: int, until: date) -> List[dict]:
    """Banister fitness/fatigue: CTL (42-day) and ATL (7-day) exponential averages of daily TRIMP."""
    rows = con.execute("SELECT session_date, SUM(trimp) AS t FROM sessions WHERE athlete_id = ? "
                       "AND trimp IS NOT NULL GROUP BY session_date ORDER BY session_date",
                       (athlete_id,)).fetchall()
    if not rows:
        return []
    daily = {r["session_date"]: r["t"] for r in rows}
    d = date.fromisoformat(rows[0]["session_date"])
    ctl = atl = 0.0
    out = []
    while d <= until:
        t = daily.get(d.isoformat(), 0.0)
        tsb = ctl - atl                         # form = yesterday's fitness - fatigue
        ctl += (t - ctl) / 42
        atl += (t - atl) / 7
        out.append(dict(day=d.isoformat(), trimp=t, ctl=ctl, atl=atl, tsb=tsb))
        d += timedelta(days=1)
    return out


def cmd_fitness(con, a) -> None:
    athletes = con.execute("SELECT * FROM athletes" + (" WHERE name = ?" if a.athlete else "") +
                           " ORDER BY name", (a.athlete,) if a.athlete else ()).fetchall()
    for ath in athletes:
        s = fitness_series(con, ath["id"], date.today())
        if not s:
            continue
        print(f"\n{ath['name']}  (CTL = fitness, 42-day; ATL = fatigue, 7-day; TSB = form)")
        print("day          TRIMP    CTL    ATL    TSB")
        for r in s[-a.days:]:
            print(f"{r['day']}  {r['trimp']:6.1f} {r['ctl']:6.1f} {r['atl']:6.1f} {r['tsb']:+6.1f}")
        if len(s) < 42:
            print(f"  note: only {len(s)} days of history; CTL becomes meaningful after ~6 weeks.")


def cmd_athlete(con, a) -> None:
    changes = [(f, v) for f, v in (("age", a.age), ("sex", a.sex), ("weight_kg", a.weight),
                                   ("rest_hr", a.rest_hr), ("max_hr", a.max_hr)) if v is not None]
    changed = bool(changes) or a.auto_max
    ath = get_athlete(con, a.name, create=changed)      # only viewing: do not create the athlete
    if ath is None:
        print(f"{a.name}: no such athlete in the database.")
        return
    p = Profile(ath["age"], ath["sex"], ath["weight_kg"], ath["rest_hr"], ath["max_hr"])
    for field, val in changes:
        setattr(p, field, val)
    if a.auto_max:
        p.max_hr = None
    problem = profile_problem(p) if changed else None
    if problem:
        sys.exit(f"Profile not saved: {problem}.")
    if changed:
        set_profile(con, ath["id"], p)
        print(f"Saved profile for {a.name}: {p.describe()}")
        print("Run 'recalc' to update this athlete's existing sessions.")
    else:
        print(f"{a.name}: {p.describe()}")


def cmd_remove(con, a) -> None:
    for sid in a.ids:
        n = con.execute("DELETE FROM sessions WHERE id = ?", (sid,)).rowcount
        print(f"session {sid}: {'removed' if n else 'not found'}")


# ==========================================================================
# Training: sensor, detection, analytics, GUI
# ==========================================================================
import tkinter as tk
from tkinter import filedialog, font as tkfont
from tkinter import messagebox, ttk

import numpy as np
import matplotlib

matplotlib.use("TkAgg")
from matplotlib.backends.backend_agg import FigureCanvasAgg  # noqa: E402
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg  # noqa: E402
from matplotlib import font_manager  # noqa: E402
from matplotlib.collections import LineCollection  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402

# ==========================================================================
# Bluetooth SIG Heart Rate profile identifiers
# ==========================================================================
HR_SERVICE_UUID = "0000180d-0000-1000-8000-00805f9b34fb"
HR_MEASUREMENT_UUID = "00002a37-0000-1000-8000-00805f9b34fb"
BATTERY_LEVEL_UUID = "00002a19-0000-1000-8000-00805f9b34fb"
BATTERY_POLL_S = 60          # read the sensor battery level once a minute

Log = Callable[[str], None]


# ==========================================================================
# Data model
# ==========================================================================
@dataclass
class RawSample:
    """One packet from the sensor, normalised across BLE / ANT+ / simulator."""
    timestamp: float
    device_hr: int                                    # HR computed by strap firmware
    rr_ms: List[float] = field(default_factory=list)  # beat-to-beat intervals
    contact: Optional[bool] = None                    # skin contact, if reported
    energy_kj: Optional[int] = None
    source: str = ""
    battery: Optional[int] = None                     # sensor battery %, if known


# ==========================================================================
# Sensor packet decoding
# ==========================================================================
def parse_ble_hr_measurement(data: bytes) -> RawSample:
    """Decode a Heart Rate Measurement characteristic (0x2A37) packet."""
    flags = data[0]
    idx = 1
    if flags & 0x01:                       # HR value is uint16
        hr = int.from_bytes(data[idx:idx + 2], "little")
        idx += 2
    else:                                  # HR value is uint8
        hr = data[idx]
        idx += 1

    contact = None
    if flags & 0x04:                       # contact status supported
        contact = bool(flags & 0x02)

    energy = None
    if flags & 0x08:                       # energy expended present
        energy = int.from_bytes(data[idx:idx + 2], "little")
        idx += 2

    rr: List[float] = []
    if flags & 0x10:                       # RR intervals present, 1/1024 s units
        while idx + 1 < len(data):
            raw = int.from_bytes(data[idx:idx + 2], "little")
            rr.append(raw * 1000.0 / 1024.0)
            idx += 2

    return RawSample(time.time(), hr, rr, contact, energy, "BLE")


# ==========================================================================
# Advanced detection algorithm
# ==========================================================================
class RRValidator:
    """
    Stage 0 - check the strap's R-R data before trusting it.

    * Units: the Bluetooth standard sends R-R in 1/1024 s. Some straps send
      milliseconds instead, which makes every beat look 2.4% shorter (HR about
      3 bpm too high). The R-R-derived HR is compared with the strap's own HR;
      if it matches only when read as milliseconds, R-R is rescaled (BLE only).
    * Beat-to-beat check: real R-R values are almost never identical many times
      in a row. If most consecutive values repeat, the strap is resending a
      value derived from its averaged HR rather than measuring each beat. Then
      the strap's HR is used directly and HRV is not shown.

    status: "checking" (not enough data yet), "ok", "synthetic" (not
    beat-to-beat) or "no_rr" (strap sends no R-R data).
    """
    CAL_PACKETS = 30          # packets with R-R + strap HR needed to decide
    UNIT_TOL = 0.008          # 0.8 % tolerance around the 1.000 / 1.024 ratios
    REPEAT_ON, REPEAT_OFF = 0.50, 0.30   # hysteresis for the repeat test

    def __init__(self):
        self.check_units = True
        self.scale = 1.0
        self.units_decided = False
        self.status = "checking"
        self.pairs: Deque[tuple[float, int]] = deque(maxlen=120)  # (median R-R, strap HR)
        self.recent: Deque[float] = deque(maxlen=60)
        self.hr_recent: Deque[int] = deque(maxlen=20)   # strap HR, to tell if HR is steady
        self.hr_packets = 0
        self.packets = 0
        self.messages: List[str] = []

    def _decide_units(self) -> None:
        ratios = sorted((60000.0 / rr) / hr for rr, hr in self.pairs)
        med = ratios[len(ratios) // 2]
        if abs(med - 1.024) < self.UNIT_TOL:
            self.scale, self.units_decided = 1.024, True
            self.messages.append("This strap sends R-R intervals in milliseconds instead of the "
                                 "Bluetooth standard 1/1024 s. Corrected automatically.")
        elif abs(med - 1.0) < self.UNIT_TOL:
            self.scale, self.units_decided = 1.0, True

    def _decide_repeats(self) -> None:
        vals = list(self.recent)
        rep = sum(a == b for a, b in zip(vals, vals[1:])) / max(1, len(vals) - 1)
        if self.status != "synthetic" and rep > self.REPEAT_ON:
            self.status = "synthetic"
            self.messages.append("This strap does not send beat-to-beat R-R data. Heart rate comes "
                                 "directly from the strap; HRV is not available.")
        elif self.status in ("checking", "synthetic") and rep < self.REPEAT_OFF:
            if self.status == "synthetic":
                self.messages.append("Beat-to-beat R-R data detected again; HRV re-enabled.")
            self.status = "ok"

    def feed(self, rr_list: List[float], device_hr: int) -> List[float]:
        """Return the R-R list in correct milliseconds."""
        self.packets += 1
        if device_hr > 0:
            self.hr_packets += 1
        for rr in rr_list:
            self.recent.append(rr)
        if device_hr > 0:
            self.hr_recent.append(device_hr)
        # Unit detection compares R-R-derived HR with the strap's smoothed HR, which
        # lags while HR is changing. Only use packets taken while HR is steady,
        # otherwise a rising HR is mistaken for a 1.024 millisecond-unit ratio.
        steady = len(self.hr_recent) >= 15 and max(self.hr_recent) - min(self.hr_recent) <= 3
        if rr_list and device_hr > 0 and steady:
            self.pairs.append((statistics.median(rr_list), device_hr))
        if self.packets % 5 == 0:
            if self.check_units and not self.units_decided and len(self.pairs) >= self.CAL_PACKETS:
                self._decide_units()
            if not self.check_units:
                self.units_decided = True
            if len(self.recent) >= 40 and (self.units_decided or len(self.pairs) >= 3 * self.CAL_PACKETS
                                         or self.packets >= 3 * self.CAL_PACKETS):
                self._decide_repeats()
            if self.status == "checking" and not self.recent and self.hr_packets >= self.CAL_PACKETS:
                self.status = "no_rr"
                self.messages.append("This strap sends no R-R data. Heart rate comes directly from "
                                     "the strap; HRV is not available.")
        return [rr * self.scale for rr in rr_list] if self.scale != 1.0 else list(rr_list)

    @property
    def use_rr(self) -> bool:
        return self.status == "ok"

    def pop_messages(self) -> List[str]:
        m, self.messages = self.messages, []
        return m


class HeartRateDetector:
    """
    Multi-stage beat detection and artifact rejection:

    0. R-R validation       - correct non-standard R-R units and detect straps
       that do not send real beat-to-beat data (see RRValidator). Until the
       R-R data is confirmed, and for such straps, the strap's own HR is used.

    1. Physiological gate   - drop R-R intervals outside 270..2000 ms (30..220 bpm).
    2. Adaptive median gate - drop beats deviating > tolerance from the rolling
       median (ectopic beats, strap-motion spikes). During warm-up the strap's
       own HR is the reference. Tolerance widens after repeated rejections so a
       genuine fast change (sprint start) is re-acquired instead of locked out.
    3. Missed-beat repair   - an interval ~2x or ~3x the median is split into
       equal beats instead of being thrown away (excluded from HRV).
    4. Sensor fusion        - beat-derived HR is blended with the strap's HR,
       weighted by a confidence score (contact, rejection rate, RR stability).
    5. Adaptive smoothing   - Kalman-style filter that reacts faster during rapid
       HR change and smooths harder during steady state or poor signal.
    """

    def __init__(self, window: int = 16, tolerance: float = 0.20):
        self.base_tolerance = tolerance
        self.tolerance = tolerance
        self.rr_hist: Deque[float] = deque(maxlen=window)
        self.hrv_hist: Deque[Optional[float]] = deque(maxlen=60)
        self.quality_hist: Deque[int] = deque(maxlen=30)
        self.consecutive_rejects = 0
        self.x: Optional[float] = None       # Kalman state
        self.p = 25.0
        self.validator = RRValidator()
        self._source_set = False
        self.last_rr: List[float] = []       # R-R as received (after unit correction)

    def _filter_rr(self, rr_list: List[float], device_hr: int = 0) -> tuple[List[float], int]:
        accepted, rejected = [], 0
        for rr in rr_list:
            if not 270.0 <= rr <= 2000.0:
                rejected += 1
                self.quality_hist.append(0)
                self.hrv_hist.append(None)
                continue

            if len(self.rr_hist) >= 4:
                med = statistics.median(self.rr_hist)
            elif device_hr > 0:
                med = 60000.0 / device_hr
            else:
                accepted.append(rr)
                self.rr_hist.append(rr)
                self.quality_hist.append(1)
                self.hrv_hist.append(rr)
                continue
            ratio = rr / med

            for n in (2, 3):                                  # missed-beat repair
                if abs(ratio - n) < 0.15:
                    split = rr / n
                    accepted.extend([split] * n)
                    self.rr_hist.extend([split] * n)
                    self.quality_hist.append(1)
                    self.hrv_hist.append(None)
                    self.consecutive_rejects = 0
                    break
            else:
                if abs(ratio - 1.0) <= self.tolerance:
                    accepted.append(rr)
                    self.rr_hist.append(rr)
                    self.quality_hist.append(1)
                    self.hrv_hist.append(rr)
                    self.consecutive_rejects = 0
                    self.tolerance = max(self.base_tolerance, self.tolerance * 0.9)
                else:
                    rejected += 1
                    self.quality_hist.append(0)
                    self.hrv_hist.append(None)
                    self.consecutive_rejects += 1
                    if self.consecutive_rejects >= 3:          # re-acquire
                        self.tolerance = min(0.6, self.tolerance + 0.1)
                        self.rr_hist.clear()
                        self.rr_hist.append(rr)
                        self.consecutive_rejects = 0
        return accepted, rejected

    def _confidence(self, contact: Optional[bool], has_rr: bool) -> float:
        if contact is False:
            return 0.05
        q = (sum(self.quality_hist) / len(self.quality_hist)) if self.quality_hist else 0.5
        stability = 1.0
        if len(self.rr_hist) >= 4:
            cv = statistics.pstdev(self.rr_hist) / statistics.mean(self.rr_hist)
            stability = max(0.0, 1.0 - cv * 4)
        conf = 0.6 * q + 0.4 * stability
        if not has_rr:
            conf *= 0.8
        return round(min(1.0, max(0.0, conf)), 2)

    @property
    def rr_status(self) -> str:
        return self.validator.status

    def rmssd(self) -> Optional[float]:
        if not self.validator.use_rr:
            return None
        rr = list(self.hrv_hist)
        diffs = [(b - a) ** 2 for a, b in zip(rr, rr[1:]) if a is not None and b is not None]
        if len(diffs) < 10:
            return None
        return math.sqrt(sum(diffs) / len(diffs))

    def _kalman(self, z: float, conf: float) -> float:
        if self.x is None:
            self.x = z
            return z
        innovation = abs(z - self.x)
        q = 0.5 + min(innovation, 30) * 0.3
        r = 4.0 + (1.0 - conf) * 40.0
        self.p += q
        k = self.p / (self.p + r)
        self.x += k * (z - self.x)
        self.p *= (1 - k)
        return self.x

    def process(self, s: RawSample) -> tuple[float, float, List[float], int]:
        if not self._source_set:                  # unit check applies to Bluetooth only
            self.validator.check_units = s.source == "BLE"
            self._source_set = True
        rr_ms = self.validator.feed(s.rr_ms, s.device_hr)
        self.last_rr = rr_ms
        if not self.validator.use_rr:
            # strap HR path: already averaged by the strap, so no extra smoothing
            conf = 0.05 if s.contact is False else 0.95 if s.contact else 0.85
            if s.device_hr > 0:
                self.x = float(s.device_hr)
            return (self.x or 0.0), conf, [], 0
        accepted, rejected = self._filter_rr(rr_ms, s.device_hr)
        conf = self._confidence(s.contact, bool(s.rr_ms))
        if self.rr_hist:
            rr_hr = 60000.0 / statistics.median(self.rr_hist)
            fused = conf * rr_hr + (1 - conf) * s.device_hr if s.device_hr else rr_hr
        else:
            fused = float(s.device_hr)
        if fused <= 0:
            return (self.x or 0.0), conf, accepted, rejected
        return self._kalman(fused, conf), conf, accepted, rejected


# ==========================================================================
# Training analytics: zones, TRIMP, calories
# ==========================================================================
ZONES = [
    (0.50, 1, "Z1 Recovery"),
    (0.60, 2, "Z2 Endurance"),
    (0.70, 3, "Z3 Tempo"),
    (0.80, 4, "Z4 Threshold"),
    (0.90, 5, "Z5 VO2max"),
]


class TrainingAnalytics:
    """Karvonen (heart-rate reserve) zones, Banister TRIMP and kcal estimate."""

    def __init__(self, age: int, rest_hr: int, max_hr: Optional[int],
                 weight_kg: float, male: bool):
        self.rest_hr = rest_hr
        self.max_hr = max_hr or round(208 - 0.7 * age)   # Tanaka formula
        self.age, self.weight, self.male = age, weight_kg, male
        self.trimp = 0.0
        self.kcal = 0.0
        self.last_t: Optional[float] = None
        self.zone_time = {z: 0.0 for z in range(1, 6)}
        self.peak_hr = 0.0
        self.hr_sum = 0.0
        self.hr_n = 0

    @property
    def avg_hr(self) -> float:
        return self.hr_sum / self.hr_n if self.hr_n else 0.0

    def hrr_fraction(self, hr: float) -> float:
        return (hr - self.rest_hr) / max(1, self.max_hr - self.rest_hr)

    def zone(self, hr: float) -> tuple[int, str]:
        frac = self.hrr_fraction(hr)
        zone, name = 1, ZONES[0][2]
        for thr, z, n in ZONES:
            if frac >= thr:
                zone, name = z, n
        if frac < ZONES[0][0]:
            name = "Warm-up"
        return zone, name

    def zone_bounds(self) -> List[tuple[str, int, int]]:
        out = []
        for i, (thr, _, name) in enumerate(ZONES):
            hi = ZONES[i + 1][0] if i + 1 < len(ZONES) else 1.0
            lo_bpm = round(self.rest_hr + thr * (self.max_hr - self.rest_hr))
            hi_bpm = round(self.rest_hr + hi * (self.max_hr - self.rest_hr))
            out.append((name, lo_bpm, hi_bpm))
        return out

    def update(self, t: float, hr: float, zone: int) -> None:
        if hr > 0:
            self.peak_hr = max(self.peak_hr, hr)
            self.hr_sum += hr
            self.hr_n += 1
        if self.last_t is None:
            self.last_t = t
            return
        dt_s = min(5.0, t - self.last_t)
        self.last_t = t
        if hr <= 0:
            return
        self.zone_time[zone] += dt_s
        frac = max(0.0, self.hrr_fraction(hr))
        b = 1.92 if self.male else 1.67
        self.trimp += (dt_s / 60.0) * frac * 0.64 * math.exp(b * frac)
        if self.male:   # Keytel et al. (2005)
            kcal_min = (-55.0969 + 0.6309 * hr + 0.1988 * self.weight + 0.2017 * self.age) / 4.184
        else:
            kcal_min = (-20.4022 + 0.4472 * hr - 0.1263 * self.weight + 0.074 * self.age) / 4.184
        self.kcal += max(0.0, kcal_min) * dt_s / 60.0


# ==========================================================================
# Sensor sources (run inside a background asyncio thread)
# ==========================================================================
async def ble_scan(log: Log, timeout: float = 8.0) -> List[tuple[str, str, int]]:
    try:
        from bleak import BleakScanner
    except ImportError:
        raise RuntimeError("Bluetooth needs the bleak package:  pip install bleak")
    log(f"Scanning for heart rate straps ({timeout:.0f} s)...")
    found = await BleakScanner.discover(timeout=timeout, return_adv=True)
    hits = []
    for dev, adv in found.values():
        uuids = [u.lower() for u in (adv.service_uuids or [])]
        name = dev.name or adv.local_name or "Unknown"
        if HR_SERVICE_UUID in uuids or "trackr" in name.lower():
            hits.append((name, dev.address, adv.rssi or -999))
    # TRACKR first, then strongest signal
    hits.sort(key=lambda h: ("trackr" not in h[0].lower(), -h[2]))
    log(f"Found {len(hits)} heart rate strap(s)." if hits else
        "No straps found. Moisten the electrodes and wear the strap to wake it.")
    return hits


async def ble_source(address: Optional[str], log: Log) -> AsyncIterator[RawSample]:
    try:
        from bleak import BleakClient
    except ImportError:
        raise RuntimeError("Bluetooth needs the bleak package:  pip install bleak")

    if not address:
        hits = await ble_scan(log)
        if not hits:
            return
        address = hits[0][1]
        log(f"Connecting to {hits[0][0]} ({address})...")

    q: asyncio.Queue[RawSample] = asyncio.Queue()

    def on_notify(_handle, data: bytearray):
        q.put_nowait(parse_ble_hr_measurement(bytes(data)))

    async def read_battery(client) -> Optional[int]:
        try:
            b = await client.read_gatt_char(BATTERY_LEVEL_UUID)
            return int(b[0]) if b and 0 <= b[0] <= 100 else None
        except Exception:
            return None                             # strap has no Battery Service

    batt: Optional[int] = None
    ever_connected = False
    while True:                                    # auto-reconnect loop
        try:
            async with BleakClient(address, timeout=15.0) as client:
                ever_connected = True
                batt = await read_battery(client)
                log("Connected via Bluetooth." + (f" Sensor battery {batt}%." if batt is not None else ""))
                await client.start_notify(HR_MEASUREMENT_UUID, on_notify)
                last_batt = time.monotonic()
                while client.is_connected:
                    if time.monotonic() - last_batt >= BATTERY_POLL_S:
                        last_batt = time.monotonic()
                        batt = await read_battery(client) or batt
                    try:
                        sample = await asyncio.wait_for(q.get(), timeout=5.0)
                    except asyncio.TimeoutError:
                        continue
                    sample.battery = batt
                    yield sample
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if ever_connected:
                log(f"Bluetooth link lost ({exc}). Reconnecting in 3 s...")
            else:
                log(f"Waiting for the heart rate strap ({address})... "
                    "Moisten the electrodes and put the strap on to wake it.")
        await asyncio.sleep(3)


async def ant_source(device_id: int, log: Log) -> AsyncIterator[RawSample]:
    """ANT+ Heart Rate profile (device type 120) via the openant library."""
    try:
        from openant.easy.node import Node
        from openant.devices import ANTPLUS_NETWORK_KEY
        from openant.devices.heart_rate import HeartRate
    except ImportError:
        raise RuntimeError("ANT+ needs openant and an ANT+ USB stick:  pip install openant")

    loop = asyncio.get_running_loop()
    q: asyncio.Queue[RawSample] = asyncio.Queue()
    state = {"t": None, "n": None}

    node = Node()
    node.set_network_key(0x00, ANTPLUS_NETWORK_KEY)
    device = HeartRate(node, device_id=device_id)

    def on_found():
        loop.call_soon_threadsafe(log, f"ANT+ strap found: {device}")

    def on_data(_page, _page_name, data):
        hr = int(getattr(data, "heart_rate", 0) or 0)
        bt = getattr(data, "beat_time", None)      # field names vary by openant version
        bc = getattr(data, "beat_count", None)
        rr: List[float] = []
        if bt is not None and bc is not None:
            if state["t"] is not None and bc != state["n"]:
                dn = (bc - state["n"]) % 256
                dt = bt - state["t"]
                if isinstance(bt, int):            # raw 1/1024 s ticks
                    dt = (dt % 65536) / 1024.0
                elif dt < 0:
                    dt += 64.0
                if dn == 1 and dt > 0:
                    rr.append(dt * 1000.0)
            state["t"], state["n"] = bt, bc
        for field_name in ("battery_percentage", "battery_level", "battery"):
            v = getattr(data, field_name, None)
            if isinstance(v, (int, float)) and 0 <= v <= 100:
                state["bat"] = int(v)
                break
        loop.call_soon_threadsafe(q.put_nowait, RawSample(time.time(), hr, rr, None, None, "ANT+",
                                                          state.get("bat")))

    device.on_found = on_found
    device.on_device_data = on_data
    threading.Thread(target=node.start, daemon=True).start()
    log("Listening for ANT+ heart rate strap...")
    try:
        while True:
            yield await q.get()
    finally:
        for fn in (device.close_channel, node.stop):
            try:
                fn()
            except Exception:
                pass


async def sim_source(log: Log) -> AsyncIterator[RawSample]:
    """Simulated workout: warm-up, intervals, cool-down, with injected artifacts."""
    t0 = time.time()
    rr_acc = 0.0
    log("Simulator connected (warm-up -> intervals -> cool-down, 2-min cycle).")
    while True:
        el = time.time() - t0
        phase = el % 120
        if phase < 20:
            target = 75 + phase * 2.5
        elif phase < 80:
            target = 165 if int((phase - 20) // 15) % 2 == 0 else 140
        else:
            target = 140 - (phase - 80) * 1.5
        target += 3 * math.sin(el / 4)

        rr_list = []
        while rr_acc < 1000:
            rr = 60000.0 / target + random.gauss(0, 12)
            r = random.random()
            if r < 0.03:
                rr *= 0.55          # ectopic / noise spike
            elif r < 0.05:
                rr *= 2.0           # missed beat
            rr_list.append(rr)
            rr_acc += rr
        rr_acc -= 1000
        contact = random.random() > 0.01
        dev_hr = int(target + random.gauss(0, 2)) if contact else 0
        battery = max(5, 92 - int(el // 600))      # simulated: -1 % per 10 min
        yield RawSample(time.time(), dev_hr, rr_list, contact, None, "SIM", battery)
        await asyncio.sleep(1.0)


class SensorWorker:
    """Runs a sensor source in its own thread + asyncio loop, posting to a queue."""

    def __init__(self, source: str, address: Optional[str], ant_id: int, out: queue.Queue):
        self.source, self.address, self.ant_id, self.out = source, address, ant_id, out
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.task: Optional[asyncio.Task] = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        if self.loop and self.task and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.task.cancel)

    def _log(self, msg: str) -> None:
        self.out.put(("status", msg))

    def _run(self) -> None:
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.task = self.loop.create_task(self._main())
        try:
            self.loop.run_until_complete(self.task)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self._log(f"Sensor error: {exc}")
        finally:
            self.loop.close()
            self.out.put(("disconnected", self))

    async def _main(self) -> None:
        if self.source == "ble":
            gen = ble_source(self.address, self._log)
        elif self.source == "ant":
            gen = ant_source(self.ant_id, self._log)
        else:
            gen = sim_source(self._log)
        try:
            async for raw in gen:
                self.out.put(("sample", raw))
        finally:
            await gen.aclose()


# ==========================================================================
# GUI
# ==========================================================================
BG, PANEL, PANEL2 = "#0f1419", "#182028", "#1f2933"
FG, MUTED, ACCENT = "#e6edf3", "#8b98a5", "#ff4d5e"
ZONE_HEX = {1: "#9aa5b1", 2: "#3b82f6", 3: "#22c55e", 4: "#f59e0b", 5: "#ef4444"}
SOURCES = {"Bluetooth LE": "ble", "ANT+": "ant", "Simulator": "sim"}
FONT = "Segoe UI" if sys.platform.startswith("win") else "Helvetica"
HR_FONT = 52                       # live heart rate number
CARD_FONT = round(HR_FONT * 0.7)   # other real-time values: 70 % of the heart rate size
CARD_FONT_MIN = 24                 # below this the cards reflow into fewer columns
DEFAULT_MINUTES = 50

# Fonts for the chart / report image, with fallbacks so non-Latin names
# (e.g. Thai) render correctly. Only fonts installed on this computer are used.
_FONT_CANDIDATES = ["DejaVu Sans", "Segoe UI", "Tahoma", "Leelawadee UI", "Thonburi",
                    "Noto Sans Thai", "Noto Sans", "Garuda", "Loma", "Arial Unicode MS"]
_installed = {f.name for f in font_manager.fontManager.ttflist}
matplotlib.rcParams["font.family"] = [f for f in _FONT_CANDIDATES if f in _installed] or ["sans-serif"]

# --------------------------------------------------------------------------
# Config file (saved with the Save Config button, loaded at startup)
# --------------------------------------------------------------------------
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".trackr_hr", "config.json")
DEFAULT_CONFIG = {
    "name": "", "source": "ble", "device": "", "device_address": "", "ant_id": 0,
    "age": 30, "birth_date": "", "rest_hr": 60, "max_hr": None, "weight": 70.0, "sex": "m",
    "minutes": DEFAULT_MINUTES, "alert_hr": None,
    "panel_width": 300,        # settings panel width in pixels (drag the divider, then Save Config)
    "auto_connect": True,      # connect to the saved Bluetooth strap when the app starts
    "db_path": DEFAULT_DB,     # session database used by the Database tab
    "auto_import": True,       # import each session into the database when it is stopped
}
PANEL_MIN, PANEL_MAX = 260, 600


def parse_birth(text: str) -> Optional[date]:
    """Birth date typed as YYYY-MM-DD (also accepts / or . separators). None if blank or invalid."""
    t = (text or "").strip().replace("/", "-").replace(".", "-")
    try:
        b = date.fromisoformat(t)
    except ValueError:
        return None
    return b if date(1900, 1, 1) <= b <= date.today() else None


def age_on(b: date, today: Optional[date] = None) -> int:
    today = today or date.today()
    return today.year - b.year - ((today.month, today.day) < (b.month, b.day))


def load_config(path: str) -> tuple[dict, str]:
    """Return (config, status message). Missing or unreadable files give defaults."""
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
    if cfg["sex"] not in ("m", "f"):
        cfg["sex"] = "m"
    try:
        cfg["panel_width"] = min(PANEL_MAX, max(PANEL_MIN, int(cfg["panel_width"])))
    except (TypeError, ValueError):
        cfg["panel_width"] = DEFAULT_CONFIG["panel_width"]
    b = parse_birth(str(cfg.get("birth_date") or ""))
    cfg["birth_date"] = b.isoformat() if b else ""
    cfg["auto_connect"] = bool(cfg["auto_connect"])
    cfg["auto_import"] = bool(cfg["auto_import"])
    cfg["db_path"] = str(cfg["db_path"] or DEFAULT_DB)
    return cfg, f"Loaded saved config from {path}"


def write_config(path: str, cfg: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, path)                      # atomic: never leaves a half-written file


def safe_filename(text: str) -> str:
    """Make text safe for a file name while keeping non-Latin letters."""
    return re.sub(r'[\\/:*?"<>|\s]+', "_", text).strip("._")[:40]


def style_hr_axes(ax, a: "TrainingAnalytics", zone_fontsize: float = 8) -> None:
    """Shared look for the live chart and the session report chart."""
    ax.set_facecolor(PANEL)
    for (name, lo, hi), z in zip(a.zone_bounds(), range(1, 6)):
        ax.axhspan(lo, hi, color=ZONE_HEX[z], alpha=0.10, lw=0)
        ax.text(1.01, (lo + hi) / 2, f"{name}\n{lo}–{hi}", transform=ax.get_yaxis_transform(),
                color=ZONE_HEX[z], va="center", fontsize=zone_fontsize, fontweight="bold",
                linespacing=1.1)
    ax.grid(True, color="#2a343f", lw=0.6)
    for sp in ax.spines.values():
        sp.set_color("#2a343f")
    ax.tick_params(colors=MUTED, labelsize=9)
    ax.set_xlabel("Training time (min)", color=MUTED, fontsize=9)
    ax.set_ylabel("Heart rate (bpm)", color=MUTED, fontsize=9)


GAP_BREAK_MIN = 5 / 60      # no line is drawn across a data gap longer than 5 s
GAP_MARK_MIN = 10 / 60      # gaps of 10 s or more are shaded as "no signal"


def hr_segments(xs: List[float], ys: List[float], zs: List[int]):
    """Line segments coloured by the zone of their end point; gaps are left open."""
    if len(xs) < 2:
        return [], []
    pts = np.column_stack([xs, ys])
    keep = np.diff(pts[:, 0]) <= GAP_BREAK_MIN
    segs = np.stack([pts[:-1], pts[1:]], axis=1)[keep]
    return segs, [ZONE_HEX[z] for z, k in zip(zs[1:], keep) if k]


def draw_gap(ax, x0: float, x1: float) -> None:
    """Shade a period without heart rate data."""
    ax.axvspan(x0, x1, color=MUTED, alpha=0.18, lw=0, zorder=0)
    if x1 - x0 >= 0.25:
        ax.text((x0 + x1) / 2, 0.03, "no signal", transform=ax.get_xaxis_transform(),
                color=MUTED, fontsize=7.5, ha="center", va="bottom", rotation=90)


def hr_limits(a: "TrainingAnalytics", xs: List[float], ys: List[float], minutes: float):
    xmax = max(minutes, (xs[-1] if xs else 0))
    ymin = min([max(40, a.rest_hr - 10)] + [y - 5 for y in ys])
    ymax = max([a.max_hr + 10] + [y + 5 for y in ys])
    return xmax, ymin, ymax


def fmt_time(sec: float) -> str:
    sec = max(0, int(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


class TrackrApp(tk.Tk):
    def __init__(self, args: argparse.Namespace):
        super().__init__()
        self.config_path = args.config or CONFIG_PATH
        cfg, cfg_msg = load_config(self.config_path)
        # command-line options override the saved config for this run
        if getattr(args, "birth_date", None):
            b = parse_birth(args.birth_date)
            if b:
                cfg["birth_date"] = b.isoformat()
        for key in ("name", "source", "ant_id", "age", "rest_hr", "max_hr", "weight", "sex",
                    "minutes", "alert_hr"):
            if getattr(args, key, None) is not None:
                cfg[key] = getattr(args, key)
        if args.address:
            cfg["device"] = cfg["device_address"] = args.address
        if getattr(args, "db", None):
            cfg["db_path"] = args.db
        self.title("TRACKR HEART RATE")
        self.geometry("1320x900")
        self.minsize(1080, 860)
        self.configure(bg=BG)

        self.q: queue.Queue = queue.Queue()
        self.worker: Optional[SensorWorker] = None
        self.state = "idle"                 # idle | running | paused
        self.accum = 0.0                    # active seconds before the current run segment
        self.run_started = 0.0
        self.session_start: Optional[datetime] = None
        self.session_end: Optional[datetime] = None
        self.last_sample_mono = 0.0
        self.connected = False
        self.target_notified = False
        self.last_alert = 0.0
        self.chart_dirty = True
        self.scan_map: dict[str, str] = {}
        self.panel_width = cfg["panel_width"]
        self.auto_connect = cfg["auto_connect"]
        self.battery: Optional[int] = None
        self.battery_warned = False
        self._ready = False
        if cfg["device"] and cfg["device_address"] and cfg["device"] != cfg["device_address"]:
            self.scan_map[cfg["device"]] = cfg["device_address"]   # remembered strap

        self.detector = HeartRateDetector()
        self.analytics = TrainingAnalytics(30, 60, None, 70, True)
        self.t_min: List[float] = []
        self.hr_pts: List[float] = []
        self.z_pts: List[int] = []
        self.rows: List[list] = []
        self.pause_marks: List[float] = []
        self.gap_marks: List[tuple[float, float]] = []

        # ---- settings variables ----
        def txt(v) -> str:
            if v is None:
                return ""
            return f"{v:g}" if isinstance(v, float) else str(v)

        self.v_name = tk.StringVar(value=txt(cfg["name"]))
        self.v_source = tk.StringVar(value={v: k for k, v in SOURCES.items()}[cfg["source"]])
        self.v_device = tk.StringVar(value=txt(cfg["device"]))
        self.v_ant = tk.StringVar(value=txt(cfg["ant_id"]))
        self.v_age = tk.StringVar(value=txt(cfg["age"]))
        self.v_birth = tk.StringVar(value=txt(cfg["birth_date"]))
        self.v_rest = tk.StringVar(value=txt(cfg["rest_hr"]))
        self.v_max = tk.StringVar(value=txt(cfg["max_hr"]))
        self.v_weight = tk.StringVar(value=txt(cfg["weight"]))
        self.v_sex = tk.StringVar(value="Male" if cfg["sex"] == "m" else "Female")
        self.v_minutes = tk.StringVar(value=txt(cfg["minutes"]))
        self.v_alert = tk.StringVar(value=txt(cfg["alert_hr"]))
        self.v_db = tk.StringVar(value=txt(cfg["db_path"]) or DEFAULT_DB)
        self.v_autoimport = tk.BooleanVar(value=bool(cfg["auto_import"]))

        self._style()
        self._build()
        self._apply_athlete(preview=True)
        self._setup_chart()
        self._set_buttons()

        self._sync_age()
        for v in (self.v_age, self.v_rest, self.v_max):
            v.trace_add("write", lambda *_: self._apply_athlete(preview=True))
        self.v_birth.trace_add("write", lambda *_: self._sync_age())
        self.v_minutes.trace_add("write", lambda *_: self._on_minutes_changed())
        self.v_source.trace_add("write", lambda *_: self._on_source_changed())
        self._on_source_changed()
        if self.scan_map:
            self.dev_cb.config(values=list(self.scan_map))
        self._status(cfg_msg)
        for ev in ("<<ComboboxSelected>>", "<Return>", "<FocusOut>"):
            self.dev_cb.bind(ev, lambda e: self._refresh_connection())
        self._ready = True
        if self._auto_connect_wanted():
            self.after(300, self._refresh_connection)

        self.bind("<space>", self._space_toggle)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(150, self._poll)
        self.after(1000, self._redraw_chart)

    # ------------------------------------------------------------------ style
    def _style(self) -> None:
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure(".", background=PANEL, foreground=FG, fieldbackground=PANEL2,
                     bordercolor=PANEL2, lightcolor=PANEL2, darkcolor=PANEL2,
                     insertcolor=FG, font=(FONT, 10))
        st.configure("TLabel", background=PANEL, foreground=FG)
        st.configure("TEntry", fieldbackground=PANEL2, foreground=FG, padding=4)
        st.configure("TSpinbox", fieldbackground=PANEL2, foreground=FG, arrowcolor=FG,
                     background=PANEL2, padding=3)
        st.configure("TCombobox", fieldbackground=PANEL2, foreground=FG, arrowcolor=FG,
                     background=PANEL2, padding=3)
        st.map("TCombobox", fieldbackground=[("readonly", PANEL2), ("disabled", PANEL)],
               foreground=[("disabled", MUTED)])
        st.map("TEntry", foreground=[("disabled", MUTED)], fieldbackground=[("disabled", PANEL)])
        st.map("TSpinbox", foreground=[("disabled", MUTED)], fieldbackground=[("disabled", PANEL)])
        st.configure("Sash", sashthickness=12, gripcount=0, background=BG, lightcolor=BG,
                     darkcolor=BG, bordercolor=BG)
        st.configure("TPanedwindow", background=BG)
        self.option_add("*TCombobox*Listbox.background", PANEL2)
        self.option_add("*TCombobox*Listbox.foreground", FG)

        for name, color in (("Start", "#16a34a"), ("Pause", "#d97706"),
                            ("Resume", "#2563eb"), ("Stop", "#dc2626"), ("Small", "#334155"),
                            ("Config", "#334155"),
                            ("Primary", "#2563eb"), ("Danger", "#b91c1c")):
            size, pad = {"Small": (9, (6, 3)), "Config": (10, (8, 7)), "Primary": (9, (6, 4)), "Danger": (9, (6, 3))}.get(name, (12, (10, 10)))
            st.configure(f"{name}.TButton", background=color, foreground="white",
                         font=(FONT, size, "bold"), padding=pad, borderwidth=0)
            st.map(f"{name}.TButton",
                   background=[("disabled", "#2a333d"), ("active", color)],
                   foreground=[("disabled", "#5b6773")])

        st.configure("TNotebook", background=BG, borderwidth=0)
        st.configure("TNotebook.Tab", background=PANEL2, foreground=MUTED, padding=(16, 6),
                     font=(FONT, 10, "bold"), borderwidth=0)
        st.map("TNotebook.Tab", background=[("selected", PANEL)], foreground=[("selected", FG)])
        st.configure("Sub.TNotebook", background=PANEL)
        st.configure("Data.Treeview", background=PANEL2, fieldbackground=PANEL2, foreground=FG,
                     rowheight=22, borderwidth=0)
        st.map("Data.Treeview", background=[("selected", "#2563eb")], foreground=[("selected", "white")])
        st.configure("Treeview.Heading", background=PANEL, foreground=MUTED, font=(FONT, 9, "bold"),
                     relief="flat")
        st.map("Treeview.Heading", background=[("active", PANEL2)])
        st.configure("TCheckbutton", background=PANEL, foreground=FG)
        st.map("TCheckbutton", background=[("active", PANEL)], foreground=[("disabled", MUTED)])

    # ------------------------------------------------------------------ layout
    def _section(self, parent: tk.Widget, title: str) -> tk.Frame:
        tk.Label(parent, text=title.upper(), bg=PANEL, fg=MUTED,
                 font=(FONT, 9, "bold")).pack(anchor="w", padx=14, pady=(10, 3))
        f = tk.Frame(parent, bg=PANEL)
        f.pack(fill="x", padx=14)
        f.columnconfigure(1, weight=1)
        return f

    def _row(self, f: tk.Frame, r: int, label: str, widget: tk.Widget) -> tk.Widget:
        tk.Label(f, text=label, bg=PANEL, fg=FG, font=(FONT, 10)).grid(
            row=r, column=0, sticky="w", pady=3, padx=(0, 8))
        widget.grid(row=r, column=1, sticky="ew", pady=3)
        return widget

    def _card(self, parent: tk.Widget, title: str) -> tuple[tk.Frame, tk.Label]:
        f = tk.Frame(parent, bg=PANEL, padx=12, pady=6)
        tk.Label(f, text=title.upper(), bg=PANEL, fg=MUTED, font=(FONT, 8, "bold"),
                 anchor="w").pack(fill="x")
        v = tk.Label(f, text="--", bg=PANEL, fg=FG, font=self.card_font, anchor="w")
        v.pack(fill="x")
        return f, v

    def _layout_cards(self, cols: int) -> None:
        for i, key in enumerate(self.card_order):
            frame = self.cards[key].master
            frame.grid(row=i // cols, column=i % cols, sticky="nsew",
                       padx=(0 if i % cols == 0 else 6, 0), pady=(0 if i < cols else 6, 0))
        for c in range(4):
            self.cards_grid.columnconfigure(c, weight=1 if c < cols else 0,
                                            uniform="c" if c < cols else "")
        for r in range(4):
            self.cards_grid.rowconfigure(r, weight=1 if r < -(-len(self.card_order) // cols) else 0)
        self.card_cols = cols

    def _fit_cards(self, event=None) -> None:
        """Card values use 70 % of the heart rate size. If the cards get too narrow they
        reflow into 3 columns (and shrink as needed) so the chart keeps its height."""
        width = self.cards_grid.winfo_width()
        if width < 50:
            return
        for cols in (4, 3):
            avail = (width - (cols - 1) * 6) / cols - 26   # one card's text width in pixels
            size = CARD_FONT
            while size > 12 and self._measure(size, "00:00") > avail:
                size -= 1
            if size >= CARD_FONT_MIN:
                break
        if cols != getattr(self, "card_cols", 4):
            self._layout_cards(cols)
        self.card_avail = avail
        if size != self.card_font.cget("size"):
            self.card_font.configure(size=size)
        for key, lbl in self.cards.items():               # re-fit long texts at the new size
            self._fit_label(lbl)

    def _measure(self, size: int, text: str) -> int:
        self._probe_font.configure(size=size)
        return self._probe_font.measure(text)

    def _fit_label(self, lbl: tk.Label) -> None:
        text = lbl.cget("text")
        base = self.card_font.cget("size")
        if self._measure(base, text) <= getattr(self, "card_avail", 10 ** 6):
            lbl.config(font=self.card_font)
            return
        size = base
        while size > 9 and self._measure(size, text) > self.card_avail:
            size -= 1
        lbl.config(font=(FONT, size, "bold"))

    def _set_card(self, key: str, text: str, fg: str = FG) -> None:
        lbl = self.cards[key]
        if lbl.cget("text") != text or lbl.cget("fg") != fg:
            lbl.config(text=text, fg=fg)
            self._fit_label(lbl)

    def _build(self) -> None:
        # header
        hdr = tk.Frame(self, bg=BG)
        hdr.pack(fill="x", padx=16, pady=(12, 6))
        tk.Label(hdr, text="♥ TRACKR", bg=BG, fg=ACCENT, font=(FONT, 20, "bold")).pack(side="left")
        tk.Label(hdr, text=" HEART RATE  ·  Training", bg=BG, fg=FG,
                 font=(FONT, 16)).pack(side="left", pady=(4, 0))
        self.state_lbl = tk.Label(hdr, text="READY", bg=PANEL2, fg=FG,
                                  font=(FONT, 10, "bold"), padx=10, pady=3)
        self.state_lbl.pack(side="right")
        self.conn_lbl = tk.Label(hdr, text="● Not connected", bg=BG, fg=MUTED, font=(FONT, 10))
        self.conn_lbl.pack(side="right", padx=12)

        # status bar (packed first so it always keeps its place at the bottom)
        self.status_lbl = tk.Label(self, text="Choose a connection and press Start.", bg=PANEL2,
                                   fg=MUTED, anchor="w", padx=12, pady=5, font=(FONT, 9))
        self.status_lbl.pack(fill="x", side="bottom")

        # settings panel | main area, with a draggable divider
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=16, pady=(0, 8))
        self.tab_train = tk.Frame(self.nb, bg=BG)
        self.tab_db = tk.Frame(self.nb, bg=BG)
        self.nb.add(self.tab_train, text="  Training  ")
        self.nb.add(self.tab_db, text="  Database  ")
        self.paned = ttk.PanedWindow(self.tab_train, orient="horizontal")
        self.paned.pack(fill="both", expand=True, pady=(6, 0))

        # ---------------- left panel: settings + controls
        left = tk.Frame(self.paned, bg=PANEL, width=self.panel_width)
        self.paned.add(left, weight=0)

        self.lockable: List[tk.Widget] = []

        f = self._section(left, "Sensor")
        cb = ttk.Combobox(f, textvariable=self.v_source, values=list(SOURCES), state="readonly", width=16)
        self.lockable.append(self._row(f, 0, "Connection", cb))
        dev = tk.Frame(f, bg=PANEL)
        self.dev_cb = ttk.Combobox(dev, textvariable=self.v_device, width=14)
        self.dev_cb.pack(side="left", fill="x", expand=True)
        self.scan_btn = ttk.Button(dev, text="Scan", style="Small.TButton", command=self._scan)
        self.scan_btn.pack(side="left", padx=(4, 0))
        self._row(f, 1, "BLE device", dev)
        self.lockable.append(self.dev_cb)
        self.ant_entry = ttk.Entry(f, textvariable=self.v_ant, width=10)
        self.lockable.append(self._row(f, 2, "ANT+ ID (0=any)", self.ant_entry))

        f = self._section(left, "Athlete")
        self.lockable.append(self._row(f, 0, "Name", ttk.Entry(f, textvariable=self.v_name, width=16)))
        self.lockable.append(self._row(f, 1, "Birth date (YYYY-MM-DD)",
                                       ttk.Entry(f, textvariable=self.v_birth, width=12)))
        self.age_sp = ttk.Spinbox(f, from_=10, to=100, textvariable=self.v_age, width=8)
        self.lockable.append(self._row(f, 2, "Age", self.age_sp))
        sp = ttk.Spinbox(f, from_=30, to=120, textvariable=self.v_rest, width=8)
        self.lockable.append(self._row(f, 3, "Resting HR", sp))
        self.lockable.append(self._row(f, 4, "Max HR (blank=auto)", ttk.Entry(f, textvariable=self.v_max, width=8)))
        self.lockable.append(self._row(f, 5, "Weight (kg)", ttk.Entry(f, textvariable=self.v_weight, width=8)))
        self.lockable.append(self._row(f, 6, "Sex", ttk.Combobox(f, textvariable=self.v_sex,
                                                                 values=["Male", "Female"],
                                                                 state="readonly", width=8)))

        f = self._section(left, "Session")
        self._row(f, 0, "Training time (min)",
                  ttk.Spinbox(f, from_=1, to=600, increment=5, textvariable=self.v_minutes, width=8))
        self._row(f, 1, "HR alert (bpm)", ttk.Entry(f, textvariable=self.v_alert, width=8))

        ctl = tk.Frame(left, bg=PANEL)
        ctl.pack(fill="x", padx=14, pady=(12, 4))
        ctl.columnconfigure((0, 1), weight=1, uniform="b")
        self.btn_start = ttk.Button(ctl, text="▶  Start", style="Start.TButton", command=self.start)
        self.btn_pause = ttk.Button(ctl, text="❚❚  Pause", style="Pause.TButton", command=self.pause)
        self.btn_resume = ttk.Button(ctl, text="▶  Resume", style="Resume.TButton", command=self.resume)
        self.btn_stop = ttk.Button(ctl, text="■  Stop", style="Stop.TButton", command=self.stop)
        self.btn_start.grid(row=0, column=0, sticky="ew", padx=(0, 4), pady=4)
        self.btn_pause.grid(row=0, column=1, sticky="ew", padx=(4, 0), pady=4)
        self.btn_resume.grid(row=1, column=0, sticky="ew", padx=(0, 4), pady=4)
        self.btn_stop.grid(row=1, column=1, sticky="ew", padx=(4, 0), pady=4)
        tk.Label(left, text="Space = pause / resume", bg=PANEL, fg=MUTED,
                 font=(FONT, 8)).pack(anchor="w", padx=14)

        self.btn_config = ttk.Button(left, text="Save Config", style="Config.TButton",
                                     command=self.save_config)
        self.btn_config.pack(fill="x", padx=14, pady=(10, 2))
        tk.Label(left, text="Saved settings load automatically at startup", bg=PANEL, fg=MUTED,
                 font=(FONT, 8)).pack(anchor="w", padx=14)

        # ---------------- right panel: metrics + chart
        right = tk.Frame(self.paned, bg=BG)
        self.paned.add(right, weight=1)
        self.paned.bind("<B1-Motion>", self._on_sash_drag, add="+")
        self.paned.bind("<ButtonRelease-1>", self._on_sash_release, add="+")
        self._sash_applied = False
        self.paned.bind("<Configure>", self._apply_panel_width, add="+")

        top = tk.Frame(right, bg=BG)
        top.pack(fill="x")

        hrcard = tk.Frame(top, bg=PANEL, padx=18, pady=8, width=280, height=180)
        hrcard.pack(side="left", fill="y")
        hrcard.pack_propagate(False)
        tk.Label(hrcard, text="HEART RATE", bg=PANEL, fg=MUTED, font=(FONT, 8, "bold")).pack(anchor="w")
        hrline = tk.Frame(hrcard, bg=PANEL)
        hrline.pack(anchor="w")
        self.hr_lbl = tk.Label(hrline, text="--", bg=PANEL, fg=FG, font=(FONT, HR_FONT, "bold"))
        self.hr_lbl.pack(side="left")
        tk.Label(hrline, text="bpm", bg=PANEL, fg=MUTED, font=(FONT, 14)).pack(side="left", anchor="s", pady=(0, 16))
        self.zone_lbl = tk.Label(hrcard, text="—", bg=PANEL, fg=MUTED, font=(FONT, 12, "bold"))
        self.zone_lbl.pack(anchor="w")

        grid = tk.Frame(top, bg=BG)
        grid.pack(side="left", fill="both", expand=True, padx=(8, 0))
        self.cards_grid = grid
        self.card_font = tkfont.Font(family=FONT, size=CARD_FONT, weight="bold")
        self._probe_font = tkfont.Font(family=FONT, size=CARD_FONT, weight="bold")
        self.cards = {}
        names = [("battery", "Sensor battery"), ("remaining", "Remaining"), ("avg", "Avg HR"),
                 ("peak", "Peak HR"), ("hrv", "HRV (RMSSD)"), ("signal", "Signal"),
                 ("trimp", "Training load"), ("kcal", "Calories")]
        for key, title in names:
            self.cards[key] = self._card(grid, title)[1]
        self.card_order = [k for k, _ in names]
        self._layout_cards(4)
        grid.bind("<Configure>", self._fit_cards)

        chart_frame = tk.Frame(right, bg=PANEL)
        chart_frame.pack(fill="both", expand=True, pady=(8, 0))
        self.fig = Figure(figsize=(8, 4), dpi=100, facecolor=PANEL)
        self.ax = self.fig.add_subplot(111)
        self.canvas = FigureCanvasTkAgg(self.fig, master=chart_frame)
        self.canvas.get_tk_widget().configure(bg=PANEL, highlightthickness=0)
        self.canvas.get_tk_widget().pack(fill="both", expand=True, padx=6, pady=6)

        zf = tk.Frame(right, bg=PANEL, padx=12, pady=8)
        zf.pack(side="bottom", fill="x", pady=(8, 8), before=chart_frame)   # keep its height; chart flexes
        tk.Label(zf, text="TIME IN ZONE", bg=PANEL, fg=MUTED, font=(FONT, 8, "bold")).pack(anchor="w")
        self.zone_canvas = tk.Canvas(zf, bg=PANEL, height=38, highlightthickness=0)
        self.zone_canvas.pack(fill="x", pady=(4, 0))
        self.zone_canvas.bind("<Configure>", lambda e: self._draw_zone_bar())

        self.db = DbTab(self.tab_db, self)

    # ------------------------------------------------------------------ panel width
    def _apply_panel_width(self, event=None) -> None:
        """Set the saved panel width once the window has its real size."""
        if self._sash_applied or self.paned.winfo_width() < self.panel_width + 200:
            return
        self._sash_applied = True
        self.paned.sashpos(0, self.panel_width)

    def _on_sash_drag(self, event=None) -> None:
        try:
            pos = self.paned.sashpos(0)
        except tk.TclError:
            return
        clamped = min(PANEL_MAX, max(PANEL_MIN, pos))
        if clamped != pos:
            self.paned.sashpos(0, clamped)

    def _on_sash_release(self, event=None) -> None:
        self._on_sash_drag()
        try:
            pos = self.paned.sashpos(0)
        except tk.TclError:
            return
        if pos != self.panel_width:
            self.panel_width = pos
            self._status(f"Settings panel width {pos} px. Press Save Config to keep it.")

    # ------------------------------------------------------------------ settings
    def _int(self, var: tk.StringVar, default: Optional[int], lo: int, hi: int) -> Optional[int]:
        s = var.get().strip()
        if not s:
            return default
        v = int(float(s))
        if not lo <= v <= hi:
            raise ValueError
        return v

    def _minutes(self) -> float:
        try:
            m = float(self.v_minutes.get())
            return m if 1 <= m <= 600 else DEFAULT_MINUTES
        except ValueError:
            return DEFAULT_MINUTES

    def _apply_athlete(self, preview: bool = False) -> bool:
        try:
            age = self._int(self.v_age, 30, 10, 100)
            rest = self._int(self.v_rest, 60, 30, 120)
            mx = self._int(self.v_max, None, 120, 230)
            weight = float(self.v_weight.get() or 70)
            if not 30 <= weight <= 250:
                raise ValueError
        except ValueError:
            if not preview:
                messagebox.showerror("Settings", "Please check the athlete settings "
                                     "(age 10-100, resting HR 30-120, max HR 120-230, weight 30-250 kg).")
            return False
        a = TrainingAnalytics(age, rest, mx, weight, self.v_sex.get() == "Male")
        if not preview or self.state == "idle":
            self.analytics = a
            if preview and hasattr(self, "ax"):
                self._setup_chart()
        return True

    def _birth_card(self) -> tuple[str, str]:
        b = parse_birth(self.v_birth.get())
        if b:
            return "BIRTHDAY", f"{b.day} {b.strftime('%b %Y')}"
        return "AGE", self.v_age.get() or "—"

    def _sync_age(self) -> None:
        """With a valid birth date, age follows from it (and cannot be typed); otherwise Age is editable."""
        b = parse_birth(self.v_birth.get())
        if b and 10 <= age_on(b) <= 100:
            if self.v_age.get() != str(age_on(b)):
                self.v_age.set(str(age_on(b)))
            self.age_sp.config(state="disabled")
        elif self.state == "idle":
            self.age_sp.config(state="normal")

    def _lock_settings(self, locked: bool) -> None:
        for w in self.lockable:
            if isinstance(w, ttk.Combobox) and w is not self.dev_cb:
                w.config(state="disabled" if locked else "readonly")
            else:
                w.config(state="disabled" if locked else "normal")
        self.scan_btn.config(state="disabled" if locked else "normal")
        if not locked:
            self._sync_age()
            self._on_source_changed()

    def _on_source_changed(self) -> None:
        if self.state != "idle":
            return
        src = SOURCES.get(self.v_source.get(), "ble")
        self.dev_cb.config(state="normal" if src == "ble" else "disabled")
        self.scan_btn.config(state="normal" if src == "ble" else "disabled")
        self.ant_entry.config(state="normal" if src == "ant" else "disabled")
        if self._ready:
            self._refresh_connection()

    def _ble_address(self) -> Optional[str]:
        dev = self.v_device.get().strip()
        return self.scan_map.get(dev, dev) or None

    def _auto_connect_wanted(self) -> bool:
        """A Bluetooth strap is assigned: keep it connected even between sessions."""
        return (self.auto_connect and SOURCES.get(self.v_source.get()) == "ble"
                and self._ble_address() is not None)

    def _connect_sensor(self, ant_id: int = 0) -> None:
        if self.worker is not None:
            return
        src = SOURCES[self.v_source.get()]
        address = self._ble_address() if src == "ble" else None
        self.detector = HeartRateDetector()          # new connection: check R-R data again
        self.worker = SensorWorker(src, address, ant_id, self.q)
        self.worker.start()
        self._status(f"Connecting to {self.v_device.get().strip()}..." if src == "ble" and address
                     else "Connecting to sensor...")

    def _refresh_connection(self) -> None:
        """While idle: (re)connect to the assigned Bluetooth strap, or disconnect if none."""
        if self.state != "idle" or not self._ready:
            return
        w = self.worker
        if w is not None:
            same = (w.source == SOURCES.get(self.v_source.get()) and
                    (w.source != "ble" or w.address == self._ble_address()))
            if same and (self._auto_connect_wanted() or w.source != "ble"):
                return
            self._disconnect()
        if self._auto_connect_wanted():
            self._connect_sensor()

    def _on_minutes_changed(self) -> None:
        self.target_notified = self._elapsed() >= self._minutes() * 60
        self.chart_dirty = True

    # ------------------------------------------------------------------ chart
    def _setup_chart(self) -> None:
        ax, a = self.ax, self.analytics
        ax.clear()
        self.fig.subplots_adjust(left=0.06, right=0.88, top=0.93, bottom=0.12)
        style_hr_axes(ax, a)
        self.chart_title = ax.set_title("", color=FG, fontsize=10, loc="left")
        self.lc = LineCollection([], linewidths=2.4, capstyle="round")
        ax.add_collection(self.lc)
        (self.dot,) = ax.plot([], [], "o", ms=8, color="white", mec=ACCENT, mew=2, zorder=5)
        self.target_line = ax.axvline(self._minutes(), color=FG, ls="--", lw=1, alpha=0.5)
        for m in self.pause_marks:
            ax.axvline(m, color=MUTED, ls=":", lw=1)
        for x0, x1 in self.gap_marks:
            draw_gap(ax, x0, x1)
        self.chart_dirty = True
        self._redraw_chart(schedule=False)

    def _redraw_chart(self, schedule: bool = True) -> None:
        try:
            if self.chart_dirty:
                self.chart_dirty = False
                a, minutes = self.analytics, self._minutes()
                xs, ys = self.t_min, self.hr_pts
                segs, colors = hr_segments(xs, ys, self.z_pts)
                self.lc.set_segments(segs)
                if colors:
                    self.lc.set_colors(colors)
                self.dot.set_data(xs[-1:], ys[-1:])
                xmax, ymin, ymax = hr_limits(a, xs, ys, minutes)
                self.ax.set_xlim(0, xmax)
                self.ax.set_ylim(ymin, ymax)
                self.target_line.set_xdata([minutes, minutes])
                self.chart_title.set_text(f"Real-time heart rate · display period {minutes:g} min")
                self.canvas.draw_idle()
        finally:
            if schedule:
                self.after(1000, self._redraw_chart)

    def _draw_zone_bar(self) -> None:
        c = self.zone_canvas
        c.delete("all")
        w = max(c.winfo_width(), 100)
        total = sum(self.analytics.zone_time.values())
        x = 0.0
        if total <= 0:
            c.create_rectangle(0, 2, w, 18, fill=PANEL2, width=0)
        for z in range(1, 6):
            t = self.analytics.zone_time[z]
            if total > 0 and t > 0:
                seg = w * t / total
                c.create_rectangle(x, 2, x + seg, 18, fill=ZONE_HEX[z], width=0)
                x += seg
        for z in range(1, 6):
            t = self.analytics.zone_time[z]
            pct = 100 * t / total if total else 0
            cx = (z - 0.5) * w / 5
            c.create_text(cx, 30, text=f"Z{z}  {fmt_time(t)}  ({pct:.0f}%)",
                          fill=ZONE_HEX[z], font=(FONT, 9, "bold"))

    # ------------------------------------------------------------------ session control
    def _elapsed(self) -> float:
        if self.state == "running":
            return self.accum + (time.monotonic() - self.run_started)
        return self.accum

    def _set_buttons(self) -> None:
        st = self.state
        self.btn_start.state(["!disabled"] if st == "idle" else ["disabled"])
        self.btn_pause.state(["!disabled"] if st == "running" else ["disabled"])
        self.btn_resume.state(["!disabled"] if st == "paused" else ["disabled"])
        self.btn_stop.state(["!disabled"] if st in ("running", "paused") else ["disabled"])
        text, color = {"idle": ("READY", PANEL2), "running": ("● RECORDING", "#16a34a"),
                       "paused": ("❚❚ PAUSED", "#d97706")}[st]
        self.state_lbl.config(text=text, bg=color)

    def start(self) -> None:
        if self.state != "idle" or not self._apply_athlete(preview=False):
            return
        try:
            ant_id = self._int(self.v_ant, 0, 0, 65535) or 0
        except ValueError:
            messagebox.showerror("Settings", "ANT+ ID must be a number between 0 and 65535.")
            return

        self.t_min, self.hr_pts, self.z_pts, self.rows, self.pause_marks = [], [], [], [], []
        self.gap_marks = []
        self.accum, self.run_started = 0.0, time.monotonic()
        self.session_start = datetime.now()
        self.target_notified = False
        self.state = "running"
        self._setup_chart()
        self._draw_zone_bar()
        self._lock_settings(True)
        self._set_buttons()

        connected = self.worker is not None
        self._connect_sensor(ant_id)
        self._status("Training started. Good luck!" if connected else
                     "Training started. Connecting to sensor...")

    def pause(self) -> None:
        if self.state != "running":
            return
        self.accum += time.monotonic() - self.run_started
        self.state = "paused"
        self.analytics.last_t = None            # don't count paused time
        mark = self.accum / 60
        self.pause_marks.append(mark)
        self.ax.axvline(mark, color=MUTED, ls=":", lw=1)
        self.chart_dirty = True
        self._set_buttons()
        self._status("Paused. The sensor stays connected; press Resume to continue.")

    def resume(self) -> None:
        if self.state != "paused":
            return
        self.run_started = time.monotonic()
        self.state = "running"
        self._set_buttons()
        self._status("Resumed.")

    def stop(self, ask: bool = True) -> None:
        if self.state == "idle":
            return
        if ask and not messagebox.askyesno("Stop training", "Stop this training session and save it?"):
            return
        if self.state == "running":
            self.accum += time.monotonic() - self.run_started
        self.session_end = datetime.now()
        self.state = "idle"
        if not self._auto_connect_wanted():
            self._disconnect()                       # assigned BLE strap stays connected
        self._lock_settings(False)
        self._set_buttons()
        self.chart_dirty = True
        self._redraw_chart(schedule=False)
        self._save_and_summarize()
        if self.v_autoimport.get() and self.last_csv:
            self._auto_import(self.last_csv)

    def _space_toggle(self, event: tk.Event) -> None:
        if self.nb.select() != str(self.tab_train):
            return
        if isinstance(event.widget, (tk.Entry, ttk.Entry, ttk.Spinbox, ttk.Combobox, tk.Text, ttk.Treeview)):
            return
        if self.state == "running":
            self.pause()
        elif self.state == "paused":
            self.resume()

    def _disconnect(self) -> None:
        if self.worker:
            self.worker.stop()
            self.worker = None
        self._set_conn(False)

    # ------------------------------------------------------------------ data flow
    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "sample":
                    if self.worker is not None:
                        self._on_sample(payload)
                elif kind == "status":
                    self._status(payload)
                elif kind == "scan":
                    self._on_scan(payload)
                elif kind == "disconnected":
                    if payload is self.worker:
                        self.worker = None
                        self._set_conn(False)
                        if self.state != "idle":
                            self._status("Sensor stopped. Check the connection, then Stop and Start again.")
        except queue.Empty:
            pass
        self._tick()
        self.after(150, self._poll)

    def _on_sample(self, raw: RawSample) -> None:
        self.last_sample_mono = time.monotonic()
        self._set_conn(True, raw.source)
        hr, conf, acc, rej = self.detector.process(raw)
        zone, zname = self.analytics.zone(hr)
        rmssd = self.detector.rmssd()
        for msg in self.detector.validator.pop_messages():
            self._status(msg)

        if self.state == "running":
            self.analytics.update(raw.timestamp, hr, zone)
            el = self._elapsed()
            if hr > 0:
                if self.t_min and el / 60.0 - self.t_min[-1] >= GAP_MARK_MIN:
                    gap = (self.t_min[-1], el / 60.0)
                    self.gap_marks.append(gap)
                    draw_gap(self.ax, *gap)
                self.t_min.append(el / 60.0)
                self.hr_pts.append(hr)
                self.z_pts.append(zone)
                self.chart_dirty = True
            self.rows.append([
                datetime.fromtimestamp(raw.timestamp).isoformat(timespec="milliseconds"),
                f"{el:.1f}", f"{hr:.1f}", raw.device_hr, conf,
                f"{rmssd:.1f}" if rmssd else "", zone,
                f"{self.analytics.trimp:.2f}", f"{self.analytics.kcal:.2f}",
                " ".join(f"{r:.0f}" for r in acc), rej, raw.contact,
                " ".join(f"{r:.0f}" for r in self.detector.last_rr),
                self.detector.rr_status, self.detector.validator.scale])
            self._draw_zone_bar()

        # live display (also while paused)
        alert = self._alert_hr()
        over = alert is not None and hr >= alert
        self.hr_lbl.config(text=f"{hr:.0f}" if hr > 0 else "--",
                           fg=ACCENT if over else ZONE_HEX[zone])
        self.zone_lbl.config(text=f"{zname}  ·  {100 * hr / self.analytics.max_hr:.0f}% max",
                             fg=ZONE_HEX[zone])
        if raw.contact is False:
            self._set_card("signal", "No contact", ACCENT)
        else:
            col = "#22c55e" if conf >= 0.7 else "#f59e0b" if conf >= 0.4 else ACCENT
            self._set_card("signal", f"{conf * 100:.0f}%", col)
        st = self.detector.rr_status
        self._set_card("hrv", f"{rmssd:.0f} ms" if rmssd else
                       "n/a" if st in ("synthetic", "no_rr") else "--",
                       MUTED if st in ("synthetic", "no_rr") else FG)
        a = self.analytics
        self._set_card("avg", f"{a.avg_hr:.0f}" if a.hr_n else "--")
        self._set_card("peak", f"{a.peak_hr:.0f}" if a.hr_n else "--")
        self._set_card("trimp", f"{a.trimp:.1f}")
        self._set_card("kcal", f"{a.kcal:.0f}")
        if raw.battery is not None:
            self._set_battery(raw.battery)
        if over and time.monotonic() - self.last_alert > 5:
            self.last_alert = time.monotonic()
            self.bell()
            self._status(f"⚠ Heart rate above your {alert} bpm alert!")

    def _set_battery(self, pct: Optional[int]) -> None:
        self.battery = pct
        if pct is None:
            self._set_card("battery", "--", FG)
            return
        col = "#22c55e" if pct > 50 else "#f59e0b" if pct > 20 else ACCENT
        self._set_card("battery", f"{pct}%", col)
        if pct <= 15 and not self.battery_warned:
            self.battery_warned = True
            self._status(f"⚠ Heart rate strap battery is low ({pct}%). Replace or charge it soon.")

    def _alert_hr(self) -> Optional[int]:
        try:
            return self._int(self.v_alert, None, 60, 250)
        except ValueError:
            return None

    def _tick(self) -> None:
        el = self._elapsed()
        total = self._minutes() * 60
        if self.state != "idle":                        # elapsed time shown in the header badge
            badge = ("● RECORDING" if self.state == "running" else "❚❚ PAUSED") + f"   {fmt_time(el)}"
            if self.state_lbl.cget("text") != badge:
                self.state_lbl.config(text=badge)
        rem = total - el
        self._set_card("remaining", fmt_time(rem) if rem > 0 else f"+{fmt_time(-rem)}",
                       FG if rem > 0 else "#22c55e")
        if self.state == "running" and rem <= 0 and not self.target_notified:
            self.target_notified = True
            self.bell()
            self._status(f"🎯 Target training time of {self._minutes():g} min reached! "
                         "Keep going or press Stop to finish.")
        if self.connected and time.monotonic() - self.last_sample_mono > 6:
            self.hr_lbl.config(text="--", fg=MUTED)
            self.conn_lbl.config(text="● No signal", fg="#f59e0b")

    def _set_conn(self, on: bool, src: str = "") -> None:
        self.connected = on
        if on:
            self.conn_lbl.config(text=f"● Connected ({src})", fg="#22c55e")
        else:
            self.conn_lbl.config(text="● Not connected", fg=MUTED)
            self.hr_lbl.config(text="--", fg=FG)
            self.zone_lbl.config(text="—", fg=MUTED)
            self._set_battery(None)

    def _status(self, msg: str) -> None:
        self.status_lbl.config(text=msg)

    # ------------------------------------------------------------------ BLE scan
    def _scan(self) -> None:
        self.scan_btn.config(state="disabled")

        def job():
            try:
                hits = asyncio.run(ble_scan(lambda m: self.q.put(("status", m))))
            except Exception as exc:
                self.q.put(("status", f"Scan failed: {exc}"))
                hits = []
            self.q.put(("scan", hits))

        threading.Thread(target=job, daemon=True).start()

    def _on_scan(self, hits: List[tuple[str, str, int]]) -> None:
        if self.state == "idle":
            self.scan_btn.config(state="normal")
        self.scan_map = {f"{n} ({addr})": addr for n, addr, _ in hits}
        self.dev_cb.config(values=list(self.scan_map))
        if hits:
            self.v_device.set(next(iter(self.scan_map)))

    def training_profile(self) -> "Profile":
        """Athlete profile as set on the Training tab (used to fill a missing database profile)."""
        try:
            mx = self._int(self.v_max, None, 120, 230)
        except ValueError:
            mx = None
        a = self.analytics
        return Profile(a.age, "m" if a.male else "f", a.weight, a.rest_hr, mx)

    def _auto_import(self, path: str) -> None:
        name = self.v_name.get().strip() or None
        try:
            line = self.db.import_one(path, name)
            self._status(f"Session saved and added to the database: {line}")
        except Exception as exc:
            self._status(f"Session saved, but the database import failed: {exc}")
        if self.nb.select() == str(self.tab_db):
            self.db.refresh()

    # ------------------------------------------------------------------ save
    def _save_and_summarize(self) -> None:
        self.last_csv = None
        a, el = self.analytics, self.accum
        if not self.rows:
            self._status("Session stopped. No heart rate data was recorded, nothing saved.")
            return
        os.makedirs("trackr_sessions", exist_ok=True)
        stamp = (self.session_start or datetime.now()).strftime("%Y%m%d_%H%M%S")
        who = safe_filename(self.v_name.get().strip())
        base = os.path.join("trackr_sessions", f"session_{stamp}" + (f"_{who}" if who else ""))
        self.last_csv = base + ".csv"
        with open(base + ".csv", "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["time", "elapsed_s", "hr_filtered", "hr_device", "confidence", "rmssd_ms",
                        "zone", "trimp", "kcal", "rr_accepted_ms", "rr_rejected", "contact",
                        "rr_received_ms", "rr_status", "rr_scale"])
            w.writerows(self.rows)
        try:
            self._render_report(base + ".png")
        except Exception as exc:               # never lose the CSV because of the image
            messagebox.showwarning("Session report", f"The CSV was saved, but the report image "
                                   f"could not be created:\n{exc}")

        total = sum(a.zone_time.values()) or 1
        zones = "\n".join(f"   {name:<13} {lo}-{hi} bpm   {fmt_time(a.zone_time[z])}  "
                          f"({100 * a.zone_time[z] / total:.0f}%)"
                          for (name, lo, hi), z in zip(a.zone_bounds(), range(1, 6)))
        name = self.v_name.get().strip()
        summary = ((f"Athlete:   {name}\n" if name else "") +
                   f"Duration:   {fmt_time(el)}  (target {self._minutes():g} min)\n"
                   f"Avg / Peak HR:   {a.avg_hr:.0f} / {a.peak_hr:.0f} bpm\n"
                   f"Training load (TRIMP):   {a.trimp:.1f}\n"
                   f"Calories:   {a.kcal:.0f} kcal\n\nTime in zone:\n{zones}\n\n"
                   f"Saved:\n   {os.path.abspath(base)}.csv\n   {os.path.abspath(base)}.png")
        self._status(f"Session saved to {os.path.abspath(base)}.csv")
        messagebox.showinfo("Training summary", summary)

    def _render_report(self, path: str) -> None:
        """Session report image: athlete, date/time, summary, HR chart and time in zone %."""
        a, minutes = self.analytics, self._minutes()
        start = self.session_start or datetime.now()
        end = self.session_end or datetime.now()
        name = self.v_name.get().strip() or "—"
        if len(name) > 26:
            name = name[:25] + "…"
        sex = self.v_sex.get()
        try:
            weight = f"{float(self.v_weight.get()):g} kg"
        except ValueError:
            weight = "—"
        same_day = start.date() == end.date()
        when = (f"{start:%d %b %Y}  ·  {start:%H:%M}–{end:%H:%M}" if same_day else
                f"{start:%d %b %Y %H:%M} – {end:%d %b %H:%M}")

        fig = Figure(figsize=(13, 8.6), dpi=130, facecolor=BG)
        FigureCanvasAgg(fig)
        gs = fig.add_gridspec(3, 1, height_ratios=[1.55, 4.3, 1.0], hspace=0.30,
                              left=0.065, right=0.865, top=0.93, bottom=0.05)

        # ---- title
        fig.text(0.065, 0.965, "♥ TRACKR", color=ACCENT, fontsize=17, fontweight="bold", va="center")
        fig.text(0.175, 0.965, "HEART RATE  ·  Training Session Report", color=FG, fontsize=14,
                 va="center")
        fig.text(0.865, 0.965, f"Resting HR {a.rest_hr}  ·  Max HR {a.max_hr} bpm", color=MUTED,
                 fontsize=10, va="center", ha="right")

        # ---- athlete + summary cards
        hx = fig.add_subplot(gs[0])
        hx.set_axis_off()
        hx.set_xlim(0, 1)
        hx.set_ylim(0, 1)
        cols = [0.0, 0.31, 0.43, 0.555, 0.695]
        widths = [0.30, 0.11, 0.115, 0.13, 0.305]
        rows = [
            [("NAME", name), self._birth_card(), ("SEX", sex), ("WEIGHT", weight),
             ("DATE / TIME", when)],
            [("DURATION", fmt_time(self.accum)), ("AVG HR", f"{a.avg_hr:.0f} bpm"),
             ("PEAK HR", f"{a.peak_hr:.0f} bpm"), ("LOAD (TRIMP)", f"{a.trimp:.1f}"),
             ("CALORIES", f"{a.kcal:.0f} kcal")],
        ]
        from matplotlib.patches import FancyBboxPatch
        for r, row in enumerate(rows):
            y0 = 0.54 if r == 0 else 0.0
            for (label, value), x, w in zip(row, cols, widths):
                hx.add_patch(FancyBboxPatch((x, y0), w - 0.01, 0.44, boxstyle="round,pad=0,rounding_size=0.015",
                                            fc=PANEL, ec="none", transform=hx.transAxes, clip_on=False))
                hx.text(x + 0.012, y0 + 0.33, label, color=MUTED, fontsize=8, fontweight="bold",
                        va="center", transform=hx.transAxes)
                hx.text(x + 0.012, y0 + 0.14, value, color=FG, fontsize=13 if label != "DATE / TIME" else 12,
                        fontweight="bold", va="center", transform=hx.transAxes)

        # ---- heart rate chart
        ax = fig.add_subplot(gs[1])
        style_hr_axes(ax, a, zone_fontsize=8.5)
        ax.set_title(f"Heart rate · training time {minutes:g} min", color=FG, fontsize=10, loc="left")
        segs, colors = hr_segments(self.t_min, self.hr_pts, self.z_pts)
        if len(segs):
            ax.add_collection(LineCollection(segs, colors=colors, linewidths=2.0, capstyle="round"))
        ax.axvline(minutes, color=FG, ls="--", lw=1, alpha=0.5)
        for m in self.pause_marks:
            ax.axvline(m, color=MUTED, ls=":", lw=1)
        for x0, x1 in self.gap_marks:
            draw_gap(ax, x0, x1)
        xmax, ymin, ymax = hr_limits(a, self.t_min, self.hr_pts, minutes)
        ax.set_xlim(0, xmax)
        ax.set_ylim(ymin, ymax)
        if self.hr_pts:
            i = int(np.argmax(self.hr_pts))
            ax.plot([self.t_min[i]], [self.hr_pts[i]], "o", ms=6, color="white", mec=ACCENT, mew=1.5, zorder=5)
            ax.annotate(f"Peak {self.hr_pts[i]:.0f}", (self.t_min[i], self.hr_pts[i]),
                        xytext=(6, 6), textcoords="offset points", color=FG, fontsize=8)

        # ---- time in zone %
        zx = fig.add_subplot(gs[2])
        zx.set_axis_off()
        zx.set_xlim(0, 1)
        zx.set_ylim(0, 1)
        zx.text(0, 1.02, "TIME IN ZONE", color=MUTED, fontsize=9, fontweight="bold", va="bottom",
                transform=zx.transAxes)
        total = sum(a.zone_time.values())
        x = 0.0
        if total <= 0:
            zx.barh(0.72, 1.0, height=0.32, left=0, color=PANEL2)
        for z in range(1, 6):
            t = a.zone_time[z]
            if total > 0 and t > 0:
                w = t / total
                zx.barh(0.72, w, height=0.32, left=x, color=ZONE_HEX[z])
                if w >= 0.06:
                    zx.text(x + w / 2, 0.72, f"{100 * w:.0f}%", color=BG, fontsize=10,
                            fontweight="bold", ha="center", va="center")
                x += w
        for (zname, lo, hi), z in zip(a.zone_bounds(), range(1, 6)):
            t = a.zone_time[z]
            pct = 100 * t / total if total else 0
            cx = (z - 0.5) / 5
            zx.text(cx, 0.30, f"{zname}  {pct:.0f}%", color=ZONE_HEX[z], fontsize=10,
                    fontweight="bold", ha="center", va="center")
            zx.text(cx, 0.06, f"{fmt_time(t)}  ·  {lo}–{hi} bpm", color=MUTED, fontsize=8.5,
                    ha="center", va="center")

        fig.savefig(path, facecolor=BG)

    # ------------------------------------------------------------------ config
    def save_config(self) -> None:
        if self.state == "idle" and not self._apply_athlete(preview=False):
            return
        try:
            ant_id = self._int(self.v_ant, 0, 0, 65535) or 0
            alert = self._int(self.v_alert, None, 60, 250)
            minutes = float(self.v_minutes.get())
            if not 1 <= minutes <= 600:
                raise ValueError
        except ValueError:
            messagebox.showerror("Save Config", "Please check the settings:\n"
                                 "ANT+ ID 0-65535, HR alert 60-250 bpm (or blank), "
                                 "training time 1-600 min.")
            return
        birth_text = self.v_birth.get().strip()
        if birth_text and parse_birth(birth_text) is None:
            messagebox.showerror("Save Config", "Birth date must be a real date as YYYY-MM-DD "
                                 "(for example 1964-09-22), or leave it blank.")
            return
        dev = self.v_device.get().strip()
        cfg = {
            "name": self.v_name.get().strip(),
            "source": SOURCES.get(self.v_source.get(), "ble"),
            "device": dev,
            "device_address": self.scan_map.get(dev, dev),
            "ant_id": ant_id,
            "age": self._int(self.v_age, 30, 10, 100),
            "birth_date": parse_birth(birth_text).isoformat() if birth_text else "",
            "rest_hr": self._int(self.v_rest, 60, 30, 120),
            "max_hr": self._int(self.v_max, None, 120, 230),
            "weight": float(self.v_weight.get() or 70),
            "sex": "m" if self.v_sex.get() == "Male" else "f",
            "minutes": int(minutes) if minutes == int(minutes) else minutes,
            "alert_hr": alert,
            "panel_width": self.panel_width,
            "auto_connect": self.auto_connect,
            "db_path": self.v_db.get().strip() or DEFAULT_DB,
            "auto_import": bool(self.v_autoimport.get()),
        }
        try:
            write_config(self.config_path, cfg)
        except OSError as exc:
            messagebox.showerror("Save Config", f"Could not save the config:\n{exc}")
            return
        self._status(f"Config saved to {self.config_path}. It will load automatically next time.")
        self.btn_config.config(text="✓  Saved")
        self.after(1800, lambda: self.btn_config.config(text="Save Config"))

    def _on_close(self) -> None:
        if self.state != "idle":
            ans = messagebox.askyesnocancel("Quit", "A training session is in progress.\n"
                                            "Save it before quitting?")
            if ans is None:
                return
            if ans:
                self.stop(ask=False)
        self._disconnect()
        self.destroy()


# ==========================================================================
# Database reports (shared by the Database tab, CSV export and the CLI)
# ==========================================================================
ALL_ATH = "All athletes"
YESNO = {1: "yes", 0: "no"}


def tsb_status(tsb: float) -> str:
    """Form (TSB) bands: +5 and above fresh, -10..+5 balanced, -10..-25 moderate fatigue, below -25 overreaching."""
    if tsb > 5:
        return "Fresh"
    if tsb >= -10:
        return "Balanced"
    if tsb >= -25:
        return "Moderate fatigue"
    return "Overreaching"


def report_sessions(con, athlete: Optional[str] = None) -> tuple[List[str], List[list]]:
    header = ["id", "athlete", "date", "start", "end", "minutes", "avg_hr", "max_hr", "trimp", "kcal",
              "z1_pct", "z2_pct", "z3_pct", "z4_pct", "z5_pct", "hrr60", "hrr_peak_hr", "hrr_valid",
              "hrr_note", "gaps", "gap_s", "hr_source", "corrected", "metrics_source", "rr_status",
              "rr_scale", "notes", "source_file"]
    q = ("SELECT v.id, v.athlete, v.session_date, v.start_time, v.end_time, v.minutes, v.avg_hr, v.max_hr, "
         "v.trimp, v.kcal, v.z1_pct, v.z2_pct, v.z3_pct, v.z4_pct, v.z5_pct, "
         "CASE WHEN v.hrr_valid = 1 THEN v.hrr60_bpm END, v.hrr_peak_hr, v.hrr_valid, v.hrr_note, "
         "v.gaps, v.gap_s, v.hr_source, v.corrected, v.metrics_source, s.rr_status, s.rr_scale, s.notes, "
         "v.source_file FROM v_sessions v JOIN sessions s ON s.id = v.id"
         + (" WHERE v.athlete = ?" if athlete else "") + " ORDER BY v.start_time")
    rows = []
    for r in con.execute(q, (athlete,) if athlete else ()):
        r = list(r)
        r[17] = YESNO.get(r[17], "")
        rows.append(r)
    return header, rows


def report_weekly(con, athlete: Optional[str] = None) -> tuple[List[str], List[list]]:
    header = ["athlete", "week_start", "first_day", "sessions", "minutes", "trimp", "kcal", "avg_hr",
              "max_hr", "easy_pct", "hard_pct", "hrr_tests", "hrr_peak_hr", "hrr60"]
    w, args = where_athlete(athlete)
    q = ("SELECT athlete, week, first_day, sessions, minutes, trimp, kcal, avg_hr, max_hr, easy_pct, hard_pct, "
         f"hrr_tests, avg_hrr_peak, avg_hrr60 FROM v_weekly{w} ORDER BY athlete, week")
    return header, [list(r) for r in con.execute(q, args)]


def report_hrr(con, athlete: Optional[str] = None, valid_only: bool = False) -> tuple[List[str], List[list]]:
    header = ["id", "athlete", "start", "valid_test", "peak_hr", "hr_after_60s", "hrr60", "note"]
    w, args = where_athlete(athlete)
    rows = []
    for r in con.execute(f"SELECT * FROM v_sessions{w} ORDER BY start_time", args):
        if valid_only and r["hrr_valid"] != 1:
            continue
        peak, drop = r["hrr_peak_hr"], r["hrr60_bpm"]
        rows.append([r["id"], r["athlete"], r["start_time"], YESNO.get(r["hrr_valid"], "?"), peak,
                     None if peak is None or drop is None else round(peak - drop), drop, r["hrr_note"] or ""])
    return header, rows


def report_fitness(con, athlete: Optional[str] = None, days: Optional[int] = None) -> tuple[List[str], List[list]]:
    header = ["athlete", "day", "trimp", "ctl", "atl", "tsb", "status"]
    aths = con.execute("SELECT * FROM athletes" + (" WHERE name = ?" if athlete else "") + " ORDER BY name",
                       (athlete,) if athlete else ()).fetchall()
    rows = []
    for ath in aths:
        series = fitness_series(con, ath["id"], date.today())
        for r in (series[-days:] if days else series):
            rows.append([ath["name"], r["day"], round(r["trimp"], 1), round(r["ctl"], 1), round(r["atl"], 1),
                         round(r["tsb"], 1), tsb_status(r["tsb"])])
    return header, rows


def report_athletes(con) -> tuple[List[str], List[list]]:
    header = ["id", "name", "age", "sex", "weight_kg", "rest_hr", "max_hr", "sessions", "first_session",
              "last_session", "updated_at"]
    q = ("SELECT a.id, a.name, a.age, a.sex, a.weight_kg, a.rest_hr, a.max_hr, COUNT(s.id), MIN(s.session_date), "
         "MAX(s.session_date), a.updated_at FROM athletes a LEFT JOIN sessions s ON s.athlete_id = a.id "
         "GROUP BY a.id ORDER BY a.name")
    return header, [list(r) for r in con.execute(q)]


def report_samples(con, session_id: int) -> tuple[List[str], List[list]]:
    header = ["seq", "time", "elapsed_s", "hr", "hr_filtered", "hr_device", "confidence", "rmssd_ms", "zone",
              "rr_accepted_ms", "rr_rejected", "contact", "rr_received_ms"]
    q = ("SELECT seq, time, elapsed_s, hr, hr_filtered, hr_device, confidence, rmssd_ms, zone, rr_accepted_ms, "
         "rr_rejected, contact, rr_received_ms FROM samples WHERE session_id = ? ORDER BY seq")
    return header, [list(r) for r in con.execute(q, (session_id,))]


def write_csv(path: str, header: List[str], rows: Iterable[Iterable]) -> None:
    """UTF-8 with BOM so Excel opens Thai names correctly."""
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


def export_all_reports(con, folder: str, athlete: Optional[str] = None) -> List[str]:
    """Write sessions / weekly / hrr / fitness (all days) / athletes reports as CSV files."""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    jobs = [("sessions", report_sessions(con, athlete)), ("weekly", report_weekly(con, athlete)),
            ("hrr", report_hrr(con, athlete, False)), ("fitness", report_fitness(con, athlete, None)),
            ("athletes", report_athletes(con))]
    paths = []
    for key, (header, rows) in jobs:
        p = os.path.join(folder, f"trackr_{key}_{stamp}.csv")
        write_csv(p, header, rows)
        paths.append(p)
    return paths


def do_import(con, paths: List[str], athlete: Optional[str], force: bool, no_samples: bool) -> None:
    files = find_csvs(paths)
    if not files:
        print("No session CSV files found.")
        return
    counts = {"import": 0, "update": 0, "skip": 0, "error": 0}
    for f in files:
        try:
            line = import_file(con, f, athlete, force, not no_samples)
        except Exception as exc:                  # one bad file must not stop the whole import
            line = f"error  {os.path.basename(f)}: {type(exc).__name__}: {exc}"
        counts[line.split()[0]] += 1
        print(line)
        con.commit()
    print(f"Done: {counts['import']} imported, {counts['update']} updated, "
          f"{counts['skip']} already in the database, {counts['error']} failed.")


# ==========================================================================
# Database tab (GUI)
# ==========================================================================
def _fmt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        return str(int(v)) if v == int(v) else f"{v:.2f}".rstrip("0").rstrip(".")
    return str(v)


class DataView(tk.Frame):
    """A sortable table (Treeview) that remembers the raw rows, so it can be exported as shown."""

    def __init__(self, parent, selectmode: str = "extended"):
        super().__init__(parent, bg=PANEL)
        self.tree = ttk.Treeview(self, show="headings", selectmode=selectmode, style="Data.Treeview")
        ys = ttk.Scrollbar(self, orient="vertical", command=self.tree.yview)
        xs = ttk.Scrollbar(self, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        xs.grid(row=1, column=0, sticky="ew")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.header: List[str] = []
        self.rows: List[list] = []
        self._sorted: tuple[Optional[int], bool] = (None, False)

    def set(self, header: List[str], rows: List[list]) -> None:
        self.header, self.rows = list(header), [list(r) for r in rows]
        self._sorted = (None, False)
        t = self.tree
        t.delete(*t.get_children())
        cols = [f"c{i}" for i in range(len(header))]
        t["columns"] = cols
        for i, (c, h) in enumerate(zip(cols, header)):
            vals = [r[i] for r in self.rows if r[i] not in (None, "")]
            numeric = bool(vals) and all(isinstance(v, (int, float)) for v in vals)
            width = max(52, min(260, 8 * max([len(h)] + [len(_fmt(v)) for v in vals[:200]]) + 16))
            t.heading(c, text=h, command=lambda i=i: self.sort_by(i))
            t.column(c, width=width, anchor="e" if numeric else "w", stretch=False)
        for k, r in enumerate(self.rows):
            t.insert("", "end", iid=str(k), values=[_fmt(v) for v in r])

    def sort_by(self, i: int) -> None:
        prev, desc = self._sorted
        desc = (not desc) if prev == i else False
        self._sorted = (i, desc)
        blank = [k for k, r in enumerate(self.rows) if r[i] in (None, "")]
        bs = set(blank)
        full = [k for k in range(len(self.rows)) if k not in bs]

        def key(k):
            v = self.rows[k][i]
            return (0, v, "") if isinstance(v, (int, float)) else (1, 0, str(v).lower())
        full.sort(key=key, reverse=desc)
        for pos, k in enumerate(full + blank):
            self.tree.move(str(k), "", pos)

    def displayed_rows(self) -> List[list]:
        return [self.rows[int(i)] for i in self.tree.get_children()]

    def selected_rows(self) -> List[list]:
        return [self.rows[int(i)] for i in self.tree.selection()]

    def scroll_end(self) -> None:
        kids = self.tree.get_children()
        if kids:
            self.tree.see(kids[-1])


class _QueueWriter:
    """File-like object that forwards print() output of a worker thread to the GUI."""

    def __init__(self, q: queue.Queue):
        self.q = q

    def write(self, text: str) -> int:
        if text:
            self.q.put(("log", text))
        return len(text)

    def flush(self) -> None:
        pass


class DbTab:
    """Database tab: sessions, weekly totals, heart rate recovery, fitness, athletes, import, CSV export."""

    def __init__(self, parent: tk.Frame, app: "TrackrApp"):
        self.app, self.root = app, parent
        self.q: queue.Queue = queue.Queue()
        self.busy = False
        self.v_athlete = tk.StringVar(value=ALL_ATH)
        self.v_valid = tk.BooleanVar(value=False)
        self.v_days = tk.StringVar(value="28")
        self.v_force = tk.BooleanVar(value=False)
        self.v_nosamples = tk.BooleanVar(value=False)
        self.v_imp_ath = tk.StringVar()
        self.pv = {k: tk.StringVar() for k in ("name", "age", "sex", "weight", "rest", "max")}
        self.pv["sex"].set("Male")
        self.views: dict[str, DataView] = {}
        self.pages: dict[str, tuple[str, Optional[DataView]]] = {}
        self._build()
        app.nb.bind("<<NotebookTabChanged>>", self._on_tab, add="+")

    # ------------------------------------------------------------------ layout
    def _build(self) -> None:
        app = self.app
        bar = tk.Frame(self.root, bg=PANEL)
        bar.pack(fill="x", pady=(8, 6))
        inner = tk.Frame(bar, bg=PANEL)
        inner.pack(fill="x", padx=12, pady=8)
        tk.Label(inner, text="DATABASE", bg=PANEL, fg=MUTED, font=(FONT, 9, "bold")).pack(side="left")
        self.db_entry = ttk.Entry(inner, textvariable=app.v_db, width=32)
        self.db_entry.pack(side="left", padx=8)
        self.db_entry.bind("<Return>", lambda e: self.refresh())
        ttk.Button(inner, text="Browse…", style="Small.TButton", command=self.browse).pack(side="left")
        tk.Label(inner, text="Athlete", bg=PANEL, fg=MUTED, font=(FONT, 9, "bold")).pack(side="left", padx=(18, 6))
        self.ath_cb = ttk.Combobox(inner, textvariable=self.v_athlete, values=[ALL_ATH], state="readonly", width=22)
        self.ath_cb.pack(side="left")
        self.ath_cb.bind("<<ComboboxSelected>>", lambda e: self.refresh())
        ttk.Button(inner, text="Refresh", style="Small.TButton", command=self.refresh).pack(side="left", padx=(8, 0))
        ttk.Button(inner, text="Export all…", style="Small.TButton", command=self.export_all).pack(side="right")
        ttk.Button(inner, text="Export CSV", style="Primary.TButton", command=self.export_current).pack(
            side="right", padx=(0, 6))
        ttk.Checkbutton(inner, text="Auto-import when a session is stopped",
                        variable=app.v_autoimport).pack(side="right", padx=(0, 16))

        logf = tk.Frame(self.root, bg=PANEL)
        logf.pack(side="bottom", fill="x", pady=(8, 0))
        lh = tk.Frame(logf, bg=PANEL)
        lh.pack(fill="x", padx=12, pady=(6, 2))
        tk.Label(lh, text="LOG", bg=PANEL, fg=MUTED, font=(FONT, 8, "bold")).pack(side="left")
        ttk.Button(lh, text="Clear", style="Small.TButton", command=self.clear_log).pack(side="right")
        mono = "Consolas" if sys.platform.startswith("win") else "Menlo"
        self.log_box = tk.Text(logf, height=7, bg=PANEL2, fg=FG, insertbackground=FG, relief="flat",
                               font=(mono, 9), wrap="word", state="disabled")
        self.log_box.pack(fill="x", padx=12, pady=(0, 10))

        self.sub = ttk.Notebook(self.root, style="Sub.TNotebook")
        self.sub.pack(fill="both", expand=True)

        def page(title: str) -> tk.Frame:
            f = tk.Frame(self.sub, bg=PANEL)
            self.sub.add(f, text=f"  {title}  ")
            return f

        def register(frame: tk.Frame, key: str, view: Optional[DataView]) -> None:
            self.pages[str(frame)] = (key, view)
            if view is not None:
                self.views[key] = view

        # ---- Sessions
        f = page("Sessions")
        v = DataView(f)
        v.pack(fill="both", expand=True, padx=8, pady=(8, 4))
        sb = tk.Frame(f, bg=PANEL)
        sb.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Button(sb, text="Remove selected", style="Danger.TButton", command=self.remove_selected).pack(side="left")
        ttk.Button(sb, text="Export samples of selected", style="Small.TButton",
                   command=self.export_samples).pack(side="left", padx=6)
        self.detail = tk.Label(sb, text="Click a column heading to sort. HRR60 is shown for valid recovery tests only.",
                               bg=PANEL, fg=MUTED, anchor="w", justify="left", font=(FONT, 9))
        self.detail.pack(side="left", fill="x", expand=True, padx=8)
        v.tree.bind("<<TreeviewSelect>>", self._on_session_pick)
        register(f, "sessions", v)

        # ---- Weekly
        f = page("Weekly")
        v = DataView(f)
        v.pack(fill="both", expand=True, padx=8, pady=8)
        tk.Label(f, text="Weeks start on Monday. Z1-2 % = easy share (aim ~80 %); Z4-5 % = hard share. "
                         "HRR60 = average of valid recovery tests only.", bg=PANEL, fg=MUTED,
                 font=(FONT, 9), anchor="w").pack(fill="x", padx=10, pady=(0, 8))
        register(f, "weekly", v)

        # ---- Recovery (HRR)
        f = page("Recovery (HRR)")
        tb = tk.Frame(f, bg=PANEL)
        tb.pack(fill="x", padx=10, pady=(8, 0))
        ttk.Checkbutton(tb, text="Valid recovery tests only", variable=self.v_valid,
                        command=self.refresh).pack(side="left")
        v = DataView(f)
        v.pack(fill="both", expand=True, padx=8, pady=8)
        tk.Label(f, text="Valid test: peak reaches Zone 4+, the 2 min before it average Zone 3+, HR drops >= 5 bpm "
                         "in 30 s and keeps falling to 60 s. Compare HRR60 between tests with a similar peak HR.",
                 bg=PANEL, fg=MUTED, font=(FONT, 9), anchor="w", justify="left", wraplength=1000).pack(
            fill="x", padx=10, pady=(0, 8))
        register(f, "hrr", v)

        # ---- Fitness
        f = page("Fitness (CTL/ATL/TSB)")
        tb = tk.Frame(f, bg=PANEL)
        tb.pack(fill="x", padx=10, pady=(8, 0))
        tk.Label(tb, text="Days to show", bg=PANEL, fg=FG, font=(FONT, 10)).pack(side="left")
        ttk.Spinbox(tb, from_=1, to=3650, textvariable=self.v_days, width=6).pack(side="left", padx=6)
        ttk.Button(tb, text="Apply", style="Small.TButton", command=self.refresh).pack(side="left")
        v = DataView(f)
        v.pack(fill="both", expand=True, padx=8, pady=8)
        tk.Label(f, text="CTL = fitness (42-day), ATL = fatigue (7-day), TSB = yesterday's CTL - ATL. "
                         "Balanced -10..+5, moderate fatigue -10..-25, overreaching below -25.",
                 bg=PANEL, fg=MUTED, font=(FONT, 9), anchor="w").pack(fill="x", padx=10, pady=(0, 8))
        register(f, "fitness", v)

        # ---- Athletes
        f = page("Athletes")
        form = tk.Frame(f, bg=PANEL)
        form.pack(side="left", fill="y", padx=(12, 6), pady=10)

        def frow(r: int, label: str, w: tk.Widget) -> None:
            tk.Label(form, text=label, bg=PANEL, fg=FG, font=(FONT, 10)).grid(row=r, column=0, sticky="w",
                                                                              pady=3, padx=(0, 8))
            w.grid(row=r, column=1, sticky="ew", pady=3)

        self.name_cb = ttk.Combobox(form, textvariable=self.pv["name"], width=22)
        self.name_cb.bind("<<ComboboxSelected>>", lambda e: self.load_profile())
        frow(0, "Name", self.name_cb)
        frow(1, "Age", ttk.Spinbox(form, from_=10, to=100, textvariable=self.pv["age"], width=8))
        frow(2, "Sex", ttk.Combobox(form, textvariable=self.pv["sex"], values=["Male", "Female"],
                                    state="readonly", width=8))
        frow(3, "Weight (kg)", ttk.Entry(form, textvariable=self.pv["weight"], width=8))
        frow(4, "Resting HR", ttk.Spinbox(form, from_=30, to=120, textvariable=self.pv["rest"], width=8))
        frow(5, "Max HR (blank=auto)", ttk.Entry(form, textvariable=self.pv["max"], width=8))
        for r, (text, style, cmd) in enumerate((
                ("Save profile", "Primary.TButton", self.save_profile),
                ("Load from database", "Small.TButton", self.load_profile),
                ("Use Training tab settings", "Small.TButton", self.fill_from_training),
                ("Recalculate this athlete", "Small.TButton", lambda: self.recalc(False)),
                ("Recalculate all athletes", "Small.TButton", lambda: self.recalc(True))), start=6):
            ttk.Button(form, text=text, style=style, command=cmd).grid(row=r, column=0, columnspan=2,
                                                                       sticky="ew", pady=3)
        tk.Label(form, text="Zones, TRIMP and calories of every session are calculated from this profile. "
                            "After changing it, press Recalculate.", bg=PANEL, fg=MUTED, font=(FONT, 9),
                 wraplength=260, justify="left").grid(row=11, column=0, columnspan=2, sticky="w", pady=(8, 0))
        v = DataView(f, selectmode="browse")
        v.pack(side="left", fill="both", expand=True, padx=(0, 10), pady=10)
        v.tree.bind("<<TreeviewSelect>>", self._on_athlete_pick)
        register(f, "athletes", v)

        # ---- Import
        f = page("Import")
        box = tk.Frame(f, bg=PANEL)
        box.pack(anchor="nw", padx=14, pady=12)
        tk.Label(box, text="Athlete name (blank = from file name)", bg=PANEL, fg=FG, font=(FONT, 10)).grid(
            row=0, column=0, sticky="w", pady=3, padx=(0, 8))
        ttk.Entry(box, textvariable=self.v_imp_ath, width=24).grid(row=0, column=1, sticky="w", pady=3)
        ttk.Checkbutton(box, text="Force re-import of files already imported", variable=self.v_force).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=2)
        ttk.Checkbutton(box, text="Summaries only (do not store samples)", variable=self.v_nosamples).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=2)
        bb = tk.Frame(box, bg=PANEL)
        bb.grid(row=3, column=0, columnspan=2, sticky="w", pady=(10, 4))
        ttk.Button(bb, text="Import files…", style="Primary.TButton", command=self.import_files).pack(side="left")
        ttk.Button(bb, text="Import folder…", style="Small.TButton", command=self.import_folder).pack(
            side="left", padx=6)
        ttk.Button(bb, text="Import ./trackr_sessions", style="Small.TButton",
                   command=self.import_default).pack(side="left")
        tk.Label(box, text="Safe to repeat: files already in the database are skipped (matched by content). "
                           "Old files recorded before the R-R check are corrected automatically. "
                           "Set the athlete profile first (Athletes tab) so zones and TRIMP use it.",
                 bg=PANEL, fg=MUTED, font=(FONT, 9), wraplength=700, justify="left").grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(8, 0))
        register(f, "import", None)

    # ------------------------------------------------------------------ helpers
    def db_path(self) -> str:
        return self.app.v_db.get().strip() or DEFAULT_DB

    def athlete(self) -> Optional[str]:
        v = self.v_athlete.get()
        return None if v in ("", ALL_ATH) else v

    def log_raw(self, text: str) -> None:
        self.log_box.config(state="normal")
        self.log_box.insert("end", text)
        self.log_box.see("end")
        self.log_box.config(state="disabled")

    def say(self, msg: str) -> None:
        self.log_raw(msg.rstrip("\n") + "\n")

    def clear_log(self) -> None:
        self.log_box.config(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.config(state="disabled")

    def _read(self, fn):
        """Run fn(con) on the GUI thread (short reads); anything printed goes to the log."""
        path = self.db_path()
        if self.busy or not os.path.exists(path):
            return None
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                con = connect(path)
                try:
                    return fn(con)
                finally:
                    con.close()
        except SystemExit as exc:
            self.say(str(exc.code))
        except Exception as exc:
            self.say(f"Error: {type(exc).__name__}: {exc}")
        finally:
            out = buf.getvalue().strip()
            if out:
                self.say(out)
        return None

    def _need_db(self) -> bool:
        if os.path.exists(self.db_path()):
            return True
        messagebox.showinfo("Database", f"{self.db_path()} does not exist yet.\n"
                                        "It is created when you import the first session.")
        return False

    def _bg(self, title: str, fn: Callable, then: Optional[Callable] = None) -> None:
        """Run fn(con) in a worker thread with its own connection; print() output goes to the log."""
        if self.busy:
            messagebox.showinfo("Database", "Another database task is still running.")
            return
        self.busy = True
        self.app._status(f"{title}...")
        self.say(f"— {title}")
        path, q = self.db_path(), self.q

        def job() -> None:
            err = None
            try:
                with contextlib.redirect_stdout(_QueueWriter(q)):
                    con = connect(path)
                    try:
                        fn(con)
                        con.commit()
                    finally:
                        con.close()
            except SystemExit as exc:
                err = str(exc.code)
            except Exception as exc:
                err = f"{type(exc).__name__}: {exc}"
            q.put(("done", (title, err, then)))

        threading.Thread(target=job, daemon=True).start()
        self._poll()

    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self.log_raw(payload)
                else:
                    title, err, then = payload
                    self.busy = False
                    if err:
                        self.say(f"Error: {err}")
                        self.app._status(f"{title} failed: {err}")
                    else:
                        self.app._status(f"{title} finished.")
                    if then:
                        then()
        except queue.Empty:
            pass
        if self.busy:
            self.root.after(100, self._poll)

    def _on_tab(self, _event=None) -> None:
        if self.app.nb.select() == str(self.app.tab_db):
            self.refresh()

    # ------------------------------------------------------------------ refresh
    def _gather(self, con, athlete: Optional[str], days: int):
        names = [r[0] for r in con.execute("SELECT name FROM athletes ORDER BY name")]
        if athlete and athlete not in names:
            athlete = None
        data = {"sessions": report_sessions(con, athlete), "weekly": report_weekly(con, athlete),
                "hrr": report_hrr(con, athlete, self.v_valid.get()),
                "fitness": report_fitness(con, athlete, days), "athletes": report_athletes(con)}
        return names, athlete, data

    def refresh(self) -> None:
        if not os.path.exists(self.db_path()):
            for key, v in self.views.items():
                v.set([], [])
            self.ath_cb.config(values=[ALL_ATH])
            self.v_athlete.set(ALL_ATH)
            self.app._status(f"{self.db_path()} does not exist yet. It is created when you import the first session.")
            return
        try:
            days = max(1, int(float(self.v_days.get())))
        except ValueError:
            days = 28
            self.v_days.set("28")
        sel = self.athlete()
        res = self._read(lambda con: self._gather(con, sel, days))
        if res is None:
            return
        names, sel, data = res
        self.ath_cb.config(values=[ALL_ATH] + names)
        self.name_cb.config(values=names)
        self.v_athlete.set(sel or ALL_ATH)
        for key, (header, rows) in data.items():
            self.views[key].set(header, rows)
        self.views["fitness"].scroll_end()
        n = len(data["sessions"][1])
        self.app._status(f"Database {os.path.abspath(self.db_path())}: {n} session(s)"
                         + (f" for {sel}" if sel else "") + ".")

    def browse(self) -> None:
        p = filedialog.asksaveasfilename(title="Database file", defaultextension=".db", confirmoverwrite=False,
                                         initialfile=os.path.basename(self.db_path()),
                                         filetypes=[("SQLite database", "*.db"), ("All files", "*.*")])
        if p:
            self.app.v_db.set(p)
            self.refresh()

    # ------------------------------------------------------------------ sessions
    def _on_session_pick(self, _e=None) -> None:
        rows = self.views["sessions"].selected_rows()
        if not rows:
            return
        h = self.views["sessions"].header
        r = rows[-1]
        bits = [f"Session {r[0]}"]
        for col in ("hrr_note", "notes"):
            if r[h.index(col)]:
                bits.append(str(r[h.index(col)]))
        self.detail.config(text=" · ".join(bits) + (f"  ({len(rows)} selected)" if len(rows) > 1 else ""))

    def remove_selected(self) -> None:
        rows = self.views["sessions"].selected_rows()
        if not rows:
            messagebox.showinfo("Remove sessions", "Select one or more sessions in the table first.")
            return
        ids = [int(r[0]) for r in rows]
        if not messagebox.askyesno("Remove sessions", f"Delete {len(ids)} session(s) from the database "
                                   f"(ids {', '.join(map(str, ids))})?\nThe CSV files are not touched."):
            return
        self._bg("Removing sessions", lambda con: cmd_remove(con, argparse.Namespace(ids=ids)), then=self.refresh)

    # ------------------------------------------------------------------ athletes
    def _on_athlete_pick(self, _e=None) -> None:
        rows = self.views["athletes"].selected_rows()
        if rows:
            r = rows[0]                     # id, name, age, sex, weight_kg, rest_hr, max_hr, ...
            self.pv["name"].set(r[1] or "")
            self.pv["age"].set(_fmt(r[2]))
            self.pv["sex"].set("Female" if r[3] == "f" else "Male")
            self.pv["weight"].set(_fmt(r[4]))
            self.pv["rest"].set(_fmt(r[5]))
            self.pv["max"].set(_fmt(r[6]))

    def load_profile(self) -> None:
        name = self.pv["name"].get().strip()
        if not name:
            return
        row = self._read(lambda con: con.execute("SELECT * FROM athletes WHERE name = ?", (name,)).fetchone())
        if row is None:
            self.say(f"{name}: no such athlete in the database.")
            return
        self.pv["age"].set(_fmt(row["age"]))
        self.pv["sex"].set("Female" if row["sex"] == "f" else "Male")
        self.pv["weight"].set(_fmt(row["weight_kg"]))
        self.pv["rest"].set(_fmt(row["rest_hr"]))
        self.pv["max"].set(_fmt(row["max_hr"]))

    def fill_from_training(self) -> None:
        a = self.app
        self.pv["name"].set(a.v_name.get().strip())
        self.pv["age"].set(a.v_age.get())
        self.pv["sex"].set(a.v_sex.get())
        self.pv["weight"].set(a.v_weight.get())
        self.pv["rest"].set(a.v_rest.get())
        self.pv["max"].set(a.v_max.get())

    def _profile_args(self) -> argparse.Namespace:
        def num(key: str, cast, lo, hi, label: str):
            s = self.pv[key].get().strip()
            if not s:
                return None
            try:
                v = cast(float(s))
            except ValueError:
                raise ValueError(f"{label} must be a number.")
            if not lo <= v <= hi:
                raise ValueError(f"{label} must be between {lo} and {hi}.")
            return v
        name = self.pv["name"].get().strip()
        if not name:
            raise ValueError("Enter the athlete name.")
        mx = num("max", int, 120, 230, "Max HR")
        return argparse.Namespace(
            name=name, age=num("age", int, 10, 100, "Age"),
            sex="f" if self.pv["sex"].get() == "Female" else "m",
            weight=num("weight", float, 30, 250, "Weight"), rest_hr=num("rest", int, 30, 120, "Resting HR"),
            max_hr=mx, auto_max=mx is None)

    def save_profile(self) -> None:
        try:
            a = self._profile_args()
        except ValueError as exc:
            messagebox.showerror("Athlete profile", str(exc))
            return
        self._bg("Saving athlete profile", lambda con: cmd_athlete(con, a), then=self.refresh)

    def recalc(self, everyone: bool) -> None:
        if not self._need_db():
            return
        name = None if everyone else (self.pv["name"].get().strip() or self.athlete())
        if not everyone and not name:
            messagebox.showinfo("Recalculate", "Enter or pick an athlete name first.")
            return
        what = "all athletes" if everyone else name
        if not messagebox.askyesno("Recalculate", f"Recalculate zones, TRIMP, kcal and HRR of {what} "
                                   "from the stored samples using the saved profile?"):
            return
        self._bg("Recalculating", lambda con: recalc(con, name), then=self.refresh)

    # ------------------------------------------------------------------ import
    def _import(self, paths: List[str]) -> None:
        athlete = self.v_imp_ath.get().strip() or None
        force, nosamp = self.v_force.get(), self.v_nosamples.get()
        self._bg("Importing sessions", lambda con: do_import(con, paths, athlete, force, nosamp), then=self.refresh)

    def _start_dir(self) -> str:
        return os.path.abspath("trackr_sessions") if os.path.isdir("trackr_sessions") else os.getcwd()

    def import_files(self) -> None:
        paths = filedialog.askopenfilenames(title="Select session CSV files", initialdir=self._start_dir(),
                                            filetypes=[("TRACKR session", "*.csv"), ("All files", "*.*")])
        if paths:
            self._import(list(paths))

    def import_folder(self) -> None:
        d = filedialog.askdirectory(title="Select a folder with session CSV files", initialdir=self._start_dir())
        if d:
            self._import([d])

    def import_default(self) -> None:
        if not os.path.isdir("trackr_sessions"):
            messagebox.showinfo("Import", "No trackr_sessions folder in the current folder yet.")
            return
        self._import(["trackr_sessions"])

    def import_one(self, csv_path: str, athlete: Optional[str]) -> str:
        """Import one finished session (called by the Training tab). Fills a missing profile from the app settings."""
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            con = connect(self.db_path())
            try:
                ath = get_athlete(con, athlete or "Unknown")
                p = Profile(ath["age"], ath["sex"], ath["weight_kg"], ath["rest_hr"], ath["max_hr"])
                if not p.complete:
                    tp = self.app.training_profile()
                    if tp.complete and profile_problem(tp) is None:
                        set_profile(con, ath["id"], tp)
                con.commit()
                line = import_file(con, csv_path, athlete, False, True)
                con.commit()
            finally:
                con.close()
        if buf.getvalue().strip():
            self.say(buf.getvalue().strip())
        self.say(line)
        return line

    # ------------------------------------------------------------------ export
    def export_current(self) -> None:
        key, view = self.pages.get(self.sub.select(), (None, None))
        if view is None:
            messagebox.showinfo("Export CSV", "Open a report tab (Sessions, Weekly, Recovery, Fitness, "
                                              "Athletes) and press Export CSV.")
            return
        if not view.header:
            messagebox.showinfo("Export CSV", "There is no data to export.")
            return
        p = filedialog.asksaveasfilename(title="Export report as CSV", defaultextension=".csv",
                                         initialfile=f"trackr_{key}_{datetime.now():%Y%m%d}.csv",
                                         filetypes=[("CSV file", "*.csv")])
        if not p:
            return
        try:
            write_csv(p, view.header, view.displayed_rows())
        except OSError as exc:
            messagebox.showerror("Export CSV", f"Could not write the file:\n{exc}")
            return
        self.say(f"Exported {len(view.rows)} row(s) to {p}")
        self.app._status(f"Exported {key} report to {p}")

    def export_all(self) -> None:
        if not self._need_db():
            return
        d = filedialog.askdirectory(title="Folder for the CSV reports")
        if not d:
            return
        ath = self.athlete()
        paths = self._read(lambda con: export_all_reports(con, d, ath))
        if paths:
            for p in paths:
                self.say(f"Exported {p}")
            self.app._status(f"Exported {len(paths)} CSV reports to {d}")

    def export_samples(self) -> None:
        rows = self.views["sessions"].selected_rows()
        if len(rows) != 1:
            messagebox.showinfo("Export samples", "Select exactly one session.")
            return
        sid = int(rows[0][0])
        res = self._read(lambda con: report_samples(con, sid))
        if not res or not res[1]:
            messagebox.showinfo("Export samples", "This session was imported without samples.")
            return
        p = filedialog.asksaveasfilename(title="Export samples as CSV", defaultextension=".csv",
                                         initialfile=f"trackr_samples_session{sid}.csv",
                                         filetypes=[("CSV file", "*.csv")])
        if p:
            write_csv(p, *res)
            self.say(f"Exported {len(res[1])} sample(s) of session {sid} to {p}")


# ==========================================================================
# Database command line
# ==========================================================================
def cli_main(argv: Optional[List[str]] = None) -> None:
    """Database command line: python trackr_app.py db <command> ..."""
    global APP_CONFIG
    ap = argparse.ArgumentParser(prog="trackr_app.py db",
                                 description="Combine TRACKR session CSV files into an SQLite database.")
    ap.add_argument("--db", default=DEFAULT_DB, help=f"database file (default {DEFAULT_DB})")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("import", help="import session CSV files or folders")
    p.add_argument("paths", nargs="+", help="CSV files, folders (searched recursively) or wildcards")
    p.add_argument("--athlete", help="athlete name (default: from the file name)")
    p.add_argument("--force", action="store_true", help="re-import files that were already imported")
    p.add_argument("--no-samples", action="store_true", help="store session summaries only")

    p = sub.add_parser("athlete", help="show or set an athlete profile")
    p.add_argument("name")
    p.add_argument("--age", type=int)
    p.add_argument("--sex", choices=["m", "f"])
    p.add_argument("--weight", type=float, help="kg")
    p.add_argument("--rest-hr", type=int)
    p.add_argument("--max-hr", type=int)
    p.add_argument("--auto-max", action="store_true", help="estimate max HR from age again")

    p = sub.add_parser("recalc", help="recalculate metrics from stored samples with current profiles")
    p.add_argument("--athlete")
    for name, hlp in (("list", "list sessions"), ("weekly", "weekly totals")):
        p = sub.add_parser(name, help=hlp)
        p.add_argument("--athlete")
    p = sub.add_parser("hrr", help="heart rate recovery (HRR60) per session, with the test check")
    p.add_argument("--athlete")
    p.add_argument("--valid", action="store_true", help="show valid recovery tests only")
    p = sub.add_parser("fitness", help="fitness / fatigue / form (CTL / ATL / TSB) by day")
    p.add_argument("--athlete")
    p.add_argument("--days", type=int, default=14, help="number of days to show (at least 1)")
    p = sub.add_parser("remove", help="delete sessions by id")
    p.add_argument("ids", nargs="+", type=int)
    ap.add_argument("--app-config", default=APP_CONFIG,
                    help="TRACKR app config file to read athlete profiles from (default %(default)s)")
    a = ap.parse_args(argv)
    if a.cmd == "fitness" and a.days < 1:
        ap.error("--days must be at least 1")
    APP_CONFIG = a.app_config

    con = connect(a.db)
    try:
        if a.cmd == "import":
            files = find_csvs(a.paths)
            if not files:
                print("No session CSV files found.")
            counts = {"import": 0, "update": 0, "skip": 0, "error": 0}
            for f in files:
                try:
                    line = import_file(con, f, a.athlete, a.force, not a.no_samples)
                except Exception as exc:          # one bad file must not stop the whole import
                    line = f"error  {os.path.basename(f)}: {type(exc).__name__}: {exc}"
                counts[line.split()[0]] += 1
                print(line)
                con.commit()
            print(f"\nDone: {counts['import']} imported, {counts['update']} updated, "
                  f"{counts['skip']} already in the database, {counts['error']} failed. "
                  f"Database: {os.path.abspath(a.db)}")
        elif a.cmd == "athlete":
            cmd_athlete(con, a)
        elif a.cmd == "recalc":
            recalc(con, a.athlete)
        elif a.cmd == "list":
            cmd_list(con, a)
        elif a.cmd == "weekly":
            cmd_weekly(con, a)
        elif a.cmd == "hrr":
            cmd_hrr(con, a)
        elif a.cmd == "fitness":
            cmd_fitness(con, a)
        elif a.cmd == "remove":
            cmd_remove(con, a)
        con.commit()
    finally:
        con.close()


# ==========================================================================
# Entry point
# ==========================================================================
def main() -> None:
    global APP_CONFIG
    if len(sys.argv) > 1 and sys.argv[1] == "db":          # database command line
        cli_main(sys.argv[2:])
        return
    ap = argparse.ArgumentParser(
        description="TRACKR HEART RATE app: Training + Database tabs (BLE + ANT+). "
                    "Options override the saved config for this run only. "
                    "Database command line: python trackr_app.py db --help")
    ap.add_argument("--config", help=f"config file to load/save (default {CONFIG_PATH})")
    ap.add_argument("--db", help=f"session database file (default {DEFAULT_DB})")
    ap.add_argument("--name", help="athlete name")
    ap.add_argument("--source", choices=["ble", "ant", "sim"])
    ap.add_argument("--address", help="BLE address/UUID of the strap (auto-detect if omitted)")
    ap.add_argument("--ant-id", type=int, help="ANT+ device id (0 = any)")
    ap.add_argument("--minutes", type=float,
                    help="training time / chart display period in minutes (default 50)")
    ap.add_argument("--age", type=int)
    ap.add_argument("--birth-date", help="birth date as YYYY-MM-DD (age is calculated from it)")
    ap.add_argument("--rest-hr", type=int)
    ap.add_argument("--max-hr", type=int, help="override estimated max HR")
    ap.add_argument("--weight", type=float, help="kg")
    ap.add_argument("--sex", choices=["m", "f"])
    ap.add_argument("--alert-hr", type=int, help="alert when HR exceeds this value")
    args = ap.parse_args()
    APP_CONFIG = args.config or CONFIG_PATH          # the database reads athlete profiles from this file

    if sys.platform.startswith("win"):
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)   # crisp text on HiDPI screens
        except Exception:
            pass

    TrackrApp(args).mainloop()


if __name__ == "__main__":
    main()

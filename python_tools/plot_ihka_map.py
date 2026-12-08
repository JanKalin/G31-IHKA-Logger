#!/usr/bin/env python3
"""
Interactive HTML + Static PNG GPS Map Plotter for BMW G30/G31 IHKA_G11 CSV logs
(supports single-drive inspection and multi-drive overlay on the same route).

Outputs:
  1. Standalone interactive HTML map (Leaflet + synchronized telemetry strip chart):
     - Live metric switcher (Evap, Cabin, Cabin-Setpoint error, Front/Rear ducts,
       Flaps, PTC, Windshield Dew-Point Margin, Speed, Altitude, 12V Bus, Outside Temp)
     - Multi-drive overlay with per-drive toggles, Solo/Fit buttons, Drive-color mode,
       and optional lateral lane offset for comparing overlapping commutes
     - Linked scrubbing: hover the time-series chart to move the pin along the road,
       or click any road point to inspect the full IHKA snapshot
     - HOT_SWING / COLD_SWING markers + auto-detected Evap icing/glitch pins
  2. Optional static high-resolution PNG map (--png) rendered with matplotlib over
     cached Web Mercator basemap tiles (no extra Python dependencies beyond numpy + matplotlib).
"""

import argparse
import csv
import hashlib
import http.server
import io
import json
import math
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np


# ---------------------------------------------------------------------------
# Metric catalog (shared between interactive HTML and static PNG renderers)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class MetricSpec:
    key: str
    label: str
    unit: str
    palette: str           # "evap" | "temp" | "diverging" | "dew_margin" | "pct" | "speed" | "alt" | "volt"
    vmin: Optional[float]  # Fixed lower bound, or None for auto
    vmax: Optional[float]  # Fixed upper bound, or None for auto
    rear_only: bool = False
    group: str = "Climate"


METRIC_SPECS: List[MetricSpec] = [
    # Primary climate & bus sensors
    MetricSpec("cabin_c", "Cabin Interior Temp (Undamped)", "°C", "temp", None, None, False, "Primary"),
    MetricSpec("evap_c", "Evaporator Core Temp", "°C", "evap", -1.0, 14.0, False, "Primary"),
    MetricSpec("cabin_err_c", "Cabin − Setpoint Error", "°C", "diverging", -6.0, 6.0, False, "Primary"),
    MetricSpec("outside_c", "Outside Ambient Temp", "°C", "temp", None, None, False, "Primary"),
    MetricSpec("windshield_c", "Windshield Glass Temp (RLBS)", "°C", "temp", None, None, False, "Primary"),
    MetricSpec("dew_point_c", "Windshield Dew Point", "°C", "temp", None, None, False, "Primary"),
    MetricSpec("ws_dew_margin_c", "Windshield Dew-Point Margin", "°C", "dew_margin", -2.0, 12.0, False, "Primary"),
    MetricSpec("windshield_rh", "Windshield Humidity (RH)", "%", "pct", 0.0, 100.0, False, "Primary"),
    MetricSpec("ac_bar", "A/C Refrigerant Pressure", "bar", "pct", 0.0, 20.0, False, "Primary"),
    MetricSpec("b58_coolant_c", "Engine Coolant Temp", "°C", "temp", None, None, False, "Primary"),
    MetricSpec("battery_v", "12V Bus Voltage", "V", "volt", 11.8, 15.0, False, "Primary"),

    # Duct outlet temperatures
    MetricSpec("vent_fl_c", "Front Vent L Temp", "°C", "temp", None, None, False, "Ducts"),
    MetricSpec("vent_fr_c", "Front Vent R Temp", "°C", "temp", None, None, False, "Ducts"),
    MetricSpec("foot_fl_c", "Front Footwell L Temp", "°C", "temp", None, None, False, "Ducts"),
    MetricSpec("foot_fr_c", "Front Footwell R Temp", "°C", "temp", None, None, False, "Ducts"),
    MetricSpec("vent_rl_c", "Rear Vent L Temp", "°C", "temp", None, None, True, "Ducts"),
    MetricSpec("vent_rr_c", "Rear Vent R Temp", "°C", "temp", None, None, True, "Ducts"),
    MetricSpec("foot_rl_c", "Rear Footwell L Temp", "°C", "temp", None, None, True, "Ducts"),
    MetricSpec("foot_rr_c", "Rear Footwell R Temp", "°C", "temp", None, None, True, "Ducts"),

    # LIN stepper flaps (0xA122) — all front & rear
    MetricSpec("flap_defrost_pct", "Windshield Defrost Flap", "%", "pct", 0.0, 100.0, False, "Flaps"),
    MetricSpec("flap_vent_l_pct", "Front Vent Flap L", "%", "pct", 0.0, 100.0, False, "Flaps"),
    MetricSpec("flap_vent_r_pct", "Front Vent Flap R", "%", "pct", 0.0, 100.0, False, "Flaps"),
    MetricSpec("flap_foot_l_pct", "Front Footwell Flap L", "%", "pct", 0.0, 100.0, False, "Flaps"),
    MetricSpec("flap_foot_r_pct", "Front Footwell Flap R", "%", "pct", 0.0, 100.0, False, "Flaps"),
    MetricSpec("flap_mix_l_pct", "Front Mix Flap L", "%", "pct", 0.0, 100.0, False, "Flaps"),
    MetricSpec("flap_mix_r_pct", "Front Mix Flap R", "%", "pct", 0.0, 100.0, False, "Flaps"),
    MetricSpec("flap_rear_dist_l_pct", "Rear Distribution Flap L", "%", "pct", 0.0, 100.0, True, "Flaps"),
    MetricSpec("flap_rear_dist_r_pct", "Rear Distribution Flap R", "%", "pct", 0.0, 100.0, True, "Flaps"),
    MetricSpec("flap_rear_mix_l_pct", "Rear Mix Flap L", "%", "pct", 0.0, 100.0, True, "Flaps"),
    MetricSpec("flap_rear_mix_r_pct", "Rear Mix Flap R", "%", "pct", 0.0, 100.0, True, "Flaps"),

    # Blower & electric PTC heater
    MetricSpec("blower_pct_front", "Front Blower Power", "%", "pct", 0.0, 100.0, False, "Blower & PTC"),
    MetricSpec("blower_pct_rear", "Rear Blower Power", "%", "pct", 0.0, 100.0, True, "Blower & PTC"),
    MetricSpec("blower_step_l", "Front Blower Step L", "step", "pct", 0.0, None, False, "Blower & PTC"),
    MetricSpec("blower_step_r", "Front Blower Step R", "step", "pct", 0.0, None, False, "Blower & PTC"),
    MetricSpec("blower_step_rear", "Rear Blower Step", "step", "pct", 0.0, None, True, "Blower & PTC"),
    MetricSpec("ptc_duty_pct", "Electric PTC Heater Duty", "%", "pct", 0.0, 100.0, False, "Blower & PTC"),
    MetricSpec("ptc_temp_c", "PTC Heater PCB Temp", "°C", "temp", None, None, False, "Blower & PTC"),
    MetricSpec("ptc_current_a", "PTC Heater Current", "A", "pct", 0.0, None, False, "Blower & PTC"),

    # Target setpoints & temperature stratification
    MetricSpec("target_fl_c", "Target Setpoint FL", "°C", "temp", 16.0, 28.0, False, "Setpoints & Stratification"),
    MetricSpec("target_fr_c", "Target Setpoint FR", "°C", "temp", 16.0, 28.0, False, "Setpoints & Stratification"),
    MetricSpec("target_rl_c", "Target Setpoint RL", "°C", "temp", 16.0, 28.0, True, "Setpoints & Stratification"),
    MetricSpec("target_rr_c", "Target Setpoint RR", "°C", "temp", 16.0, 28.0, True, "Setpoints & Stratification"),
    MetricSpec("strat_l_pct", "Stratification L", "%", "diverging", 0.0, 100.0, False, "Setpoints & Stratification"),
    MetricSpec("strat_r_pct", "Stratification R", "%", "diverging", 0.0, 100.0, False, "Setpoints & Stratification"),
    MetricSpec("strat_rl_pct", "Stratification RL", "%", "diverging", 0.0, 100.0, True, "Setpoints & Stratification"),
    MetricSpec("strat_rr_pct", "Stratification RR", "%", "diverging", 0.0, 100.0, True, "Setpoints & Stratification"),

    # Climate mode flags (0/1)
    MetricSpec("ac_on", "A/C Compressor Requested", "0/1", "flag", 0.0, 1.0, False, "Climate Flags"),
    MetricSpec("max_ac_on", "MAX A/C Active", "0/1", "flag", 0.0, 1.0, False, "Climate Flags"),
    MetricSpec("sync_active", "SYNC Active", "0/1", "flag", 0.0, 1.0, False, "Climate Flags"),
    MetricSpec("auto_flap_l", "AUTO Flap Mode L", "0/1", "flag", 0.0, 1.0, False, "Climate Flags"),
    MetricSpec("auto_flap_r", "AUTO Flap Mode R", "0/1", "flag", 0.0, 1.0, False, "Climate Flags"),
    MetricSpec("auto_blower_l", "AUTO Blower Mode L", "0/1", "flag", 0.0, 1.0, False, "Climate Flags"),
    MetricSpec("auto_blower_r", "AUTO Blower Mode R", "0/1", "flag", 0.0, 1.0, False, "Climate Flags"),
    MetricSpec("recirc_on", "Recirculation Active", "0/1", "flag", 0.0, 1.0, False, "Climate Flags"),
    MetricSpec("auc_on", "AUC Auto-Recirc Active", "0/1", "flag", 0.0, 1.0, False, "Climate Flags"),
    MetricSpec("defrost_prog_on", "Max Defrost Program", "0/1", "flag", 0.0, 1.0, False, "Climate Flags"),
    MetricSpec("system_off", "IHKA System Off", "0/1", "flag", 0.0, 1.0, False, "Climate Flags"),

    # GPS kinematics & accuracy
    MetricSpec("gps_speed_kmh", "GPS Ground Speed", "km/h", "speed", 0.0, None, False, "Driving"),
    MetricSpec("gps_alt_m", "GPS Elevation", "m", "alt", None, None, False, "Driving"),
    MetricSpec("gps_bearing_deg", "GPS Bearing", "°", "alt", 0.0, 360.0, False, "Driving"),
    MetricSpec("gps_accuracy_m", "GPS Horizontal Accuracy", "m", "pct", 0.0, None, False, "Driving"),
]

METRIC_BY_KEY: Dict[str, MetricSpec] = {m.key: m for m in METRIC_SPECS}

# Color stops as (position 0..1, hex) used identically by JS (HTML) and matplotlib (PNG)
PALETTE_STOPS: Dict[str, List[Tuple[float, str]]] = {
    # Evap: red/magenta <= 2°C (icing cut-out), cyan 2..5°C (ideal), amber/orange > 8°C
    "evap": [
        (0.00, "#d500f9"),
        (0.16, "#ff1744"),
        (0.22, "#00e5ff"),
        (0.40, "#00b0ff"),
        (0.65, "#4caf50"),
        (0.85, "#ffb300"),
        (1.00, "#ff5722"),
    ],
    "temp": [
        (0.00, "#1565c0"),
        (0.25, "#00bcd4"),
        (0.50, "#66bb6a"),
        (0.75, "#ffb300"),
        (1.00, "#e53935"),
    ],
    "diverging": [
        (0.00, "#1565c0"),
        (0.25, "#4fc3f7"),
        (0.50, "#f5f5f5"),
        (0.75, "#ff8a65"),
        (1.00, "#c62828"),
    ],
    # Low/negative dew margin = fog risk (red/orange), high margin = clear (green/blue)
    "dew_margin": [
        (0.00, "#d50000"),
        (0.20, "#ff6d00"),
        (0.35, "#ffd600"),
        (0.65, "#00c853"),
        (1.00, "#0091ea"),
    ],
    "pct": [
        (0.00, "#263238"),
        (0.25, "#1e88e5"),
        (0.50, "#26a69a"),
        (0.75, "#fdd835"),
        (1.00, "#e53935"),
    ],
    "speed": [
        (0.00, "#3949ab"),
        (0.33, "#00acc1"),
        (0.66, "#7cb342"),
        (0.88, "#fb8c00"),
        (1.00, "#e53935"),
    ],
    "alt": [
        (0.00, "#2e7d32"),
        (0.35, "#9ccc65"),
        (0.65, "#fbc02d"),
        (0.85, "#d84315"),
        (1.00, "#8d6e63"),
    ],
    "volt": [
        (0.00, "#d32f2f"),
        (0.30, "#fb8c00"),
        (0.60, "#43a047"),
        (0.85, "#00acc1"),
        (1.00, "#1e88e5"),
    ],
    "flag": [
        (0.00, "#455a64"),
        (0.50, "#26a69a"),
        (1.00, "#00e676"),
    ],
}

DRIVE_COLORS = [
    "#00e5ff",
    "#ff9100",
    "#c6ff00",
    "#ff4081",
    "#b388ff",
    "#69f0ae",
    "#ffd740",
    "#40c4ff",
]


# ---------------------------------------------------------------------------
# CSV loading, derived signals, and GPS geometry utilities
# ---------------------------------------------------------------------------

def calc_dewpoint(temp_c: np.ndarray, rh_pct: np.ndarray) -> np.ndarray:
    """Magnus-Tetens dew point approximation at the windshield surface."""
    out = np.full_like(temp_c, np.nan, dtype=float)
    valid = np.isfinite(temp_c) & np.isfinite(rh_pct) & (rh_pct > 1.0)
    if not np.any(valid):
        return out
    a, b = 17.27, 237.7
    t_v = temp_c[valid]
    rh_v = np.clip(rh_pct[valid], 1.0, 100.0)
    alpha = (a * t_v) / (b + t_v) + np.log(rh_v / 100.0)
    out[valid] = (b * alpha) / (a - alpha)
    return out


def detect_evap_spikes(t: np.ndarray, y: np.ndarray, threshold_c_per_s: float = 2.5) -> List[int]:
    valid = np.isfinite(t) & np.isfinite(y)
    if np.count_nonzero(valid) < 3:
        return []
    dt_arr = np.diff(t)
    dy_arr = np.diff(y)
    with np.errstate(divide="ignore", invalid="ignore"):
        rate = np.abs(dy_arr / np.where(dt_arr > 0.05, dt_arr, np.nan))
    return [int(i + 1) for i in np.where(rate >= threshold_c_per_s)[0]]


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def friendly_drive_label(path: Path) -> str:
    m = re.search(r"(\d{8}_\d{6})", path.stem)
    if m:
        try:
            dt = datetime.strptime(m.group(1), "%Y%m%d_%H%M%S")
            return dt.strftime("%Y-%m-%d %H:%M")
        except ValueError:
            pass
    return path.stem


def parse_iso_ts(raw: str) -> Optional[datetime]:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def short_log_label(path: Path, first_ts: Optional[datetime]) -> str:
    if first_ts is not None:
        return first_ts.strftime("%H:%M:%S")
    m = re.search(r"(\d{8})_(\d{6})", path.stem)
    if m:
        return f"{m.group(2)[:2]}:{m.group(2)[2:4]}:{m.group(2)[4:6]}"
    return path.stem


def clean_num(val: float, digits: int = 2) -> Optional[float]:
    if not math.isfinite(val):
        return None
    return round(float(val), digits)


@dataclass
class DriveData:
    index: int
    name: str
    short_label: str
    file_name: str
    color: str
    zones: int
    n_rows: int
    n_gps: int
    duration_s: float
    distance_km: float
    first_ts_epoch_s: Optional[float]
    last_ts_epoch_s: Optional[float]
    timestamps: List[str]
    elapsed_s: np.ndarray
    markers: List[str]
    lat: np.ndarray
    lon: np.ndarray
    gps_valid: np.ndarray
    metrics: Dict[str, np.ndarray]
    extra: Dict[str, np.ndarray]
    evap_spike_indices: List[int]
    evap_icing_indices: List[int]


def load_drive(
    csv_path: Path,
    drive_idx: int,
    max_accuracy_m: float,
    spike_rate: float,
) -> Optional[DriveData]:
    with csv_path.open("r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
        headers = reader.fieldnames or []

    if not rows:
        print(f"[!] Skipping '{csv_path.name}': CSV contains no rows.", file=sys.stderr)
        return None

    if "gps_lat" not in headers or "gps_lon" not in headers:
        print(
            f"[!] Skipping '{csv_path.name}': no GPS columns (recorded before v1.1.0 GPS logging).",
            file=sys.stderr,
        )
        return None

    n = len(rows)

    def col_float(name: str) -> np.ndarray:
        arr = np.full(n, np.nan, dtype=float)
        if name not in headers:
            return arr
        for i, r in enumerate(rows):
            raw = (r.get(name) or "").strip()
            if raw:
                try:
                    v = float(raw)
                    arr[i] = np.nan if v == -999.0 else v
                except ValueError:
                    pass
        return arr

    timestamps = [(r.get("timestamp") or "").strip() for r in rows]
    markers = [(r.get("event_marker") or "").strip() for r in rows]
    elapsed_s = col_float("elapsed_s")
    if not np.any(np.isfinite(elapsed_s)):
        elapsed_s = np.arange(n, dtype=float)

    lat = col_float("gps_lat")
    lon = col_float("gps_lon")
    acc = col_float("gps_accuracy_m")

    gps_valid = (
        np.isfinite(lat)
        & np.isfinite(lon)
        & (np.abs(lat) <= 90.0)
        & (np.abs(lon) <= 180.0)
        & ~((lat == 0.0) & (lon == 0.0))
    )
    if max_accuracy_m > 0:
        gps_valid &= (~np.isfinite(acc)) | (acc <= max_accuracy_m)

    n_gps = int(np.count_nonzero(gps_valid))
    if n_gps == 0:
        print(
            f"[!] Skipping '{csv_path.name}': 0 valid GPS fixes (permission denied or no satellite lock).",
            file=sys.stderr,
        )
        return None

    # Load all raw numeric columns emitted by the Android logger (for metrics + tooltips)
    raw_cols = [
        "battery_v", "evap_c", "cabin_c",
        "vent_fl_c", "vent_fr_c", "foot_fl_c", "foot_fr_c",
        "vent_rl_c", "vent_rr_c", "foot_rl_c", "foot_rr_c",
        "outside_c", "windshield_c", "windshield_rh", "ac_bar", "b58_coolant_c",
        "target_fl_c", "target_fr_c", "target_rl_c", "target_rr_c", "sync_active",
        "ac_on", "max_ac_on", "auto_flap_l", "auto_flap_r", "auto_blower_l", "auto_blower_r",
        "recirc_on", "auc_on", "defrost_prog_on", "system_off",
        "blower_step_l", "blower_step_r", "blower_step_rear",
        "blower_pct_front", "blower_pct_rear",
        "ptc_duty_pct", "ptc_temp_c", "ptc_current_a",
        "strat_l_pct", "strat_r_pct", "strat_rl_pct", "strat_rr_pct",
        "flap_defrost_pct", "flap_vent_l_pct", "flap_vent_r_pct",
        "flap_foot_l_pct", "flap_foot_r_pct",
        "flap_rear_dist_l_pct", "flap_rear_dist_r_pct",
        "flap_mix_l_pct", "flap_mix_r_pct",
        "flap_rear_mix_l_pct", "flap_rear_mix_r_pct",
        "gps_alt_m", "gps_speed_kmh", "gps_bearing_deg", "gps_accuracy_m",
    ]
    cols = {c: col_float(c) for c in raw_cols}

    # Derived diagnostic metrics
    dew_c = calc_dewpoint(cols["windshield_c"], cols["windshield_rh"])
    cols["dew_point_c"] = dew_c
    cols["cabin_err_c"] = cols["cabin_c"] - cols["target_fl_c"]
    cols["ws_dew_margin_c"] = cols["windshield_c"] - dew_c

    zones = 4 if any(
        np.any(np.isfinite(cols[c]))
        for c in (
            "vent_rl_c", "vent_rr_c", "foot_rl_c", "foot_rr_c",
            "flap_rear_mix_l_pct", "flap_rear_mix_r_pct",
            "flap_rear_dist_l_pct", "flap_rear_dist_r_pct",
            "blower_pct_rear", "target_rl_c", "target_rr_c",
        )
    ) else 2

    # Compute Haversine drive distance across valid GPS fixes
    valid_idxs = np.where(gps_valid)[0]
    dist_m = 0.0
    for a, b in zip(valid_idxs[:-1], valid_idxs[1:]):
        step = haversine_m(float(lat[a]), float(lon[a]), float(lat[b]), float(lon[b]))
        if step < 2_000.0:  # ignore unrealistic teleport jumps
            dist_m += step

    duration_s = float(np.nanmax(elapsed_s) - np.nanmin(elapsed_s)) if np.any(np.isfinite(elapsed_s)) else 0.0

    # Anomaly detection: Evap dT/dt spikes & first entry into icing zone (< 2.0 °C)
    evap = cols["evap_c"]
    spike_idxs = [i for i in detect_evap_spikes(elapsed_s, evap, spike_rate) if gps_valid[i]]
    icing_idxs: List[int] = []
    in_icing = False
    for i in range(n):
        if np.isfinite(evap[i]) and evap[i] < 2.0:
            if not in_icing and gps_valid[i]:
                icing_idxs.append(i)
            in_icing = True
        elif np.isfinite(evap[i]) and evap[i] >= 2.6:
            in_icing = False

    metrics = {m.key: cols[m.key] for m in METRIC_SPECS if m.key in cols}
    extra = {
        "target_fl_c": cols["target_fl_c"],
        "target_fr_c": cols["target_fr_c"],
        "ac_on": cols["ac_on"],
        "auto_flap_l": cols["auto_flap_l"],
        "ac_bar": cols["ac_bar"],
        "gps_bearing_deg": cols["gps_bearing_deg"],
        "gps_accuracy_m": cols["gps_accuracy_m"],
        "dew_point_c": dew_c,
    }

    parsed_ts = [parse_iso_ts(t) for t in timestamps]
    first_ts = next((ts for ts in parsed_ts if ts is not None), None)
    last_ts = next((ts for ts in reversed(parsed_ts) if ts is not None), None)

    return DriveData(
        index=drive_idx,
        name=friendly_drive_label(csv_path),
        short_label=short_log_label(csv_path, first_ts),
        file_name=csv_path.name,
        color=DRIVE_COLORS[drive_idx % len(DRIVE_COLORS)],
        zones=zones,
        n_rows=n,
        n_gps=n_gps,
        duration_s=max(0.0, duration_s),
        distance_km=dist_m / 1000.0,
        first_ts_epoch_s=first_ts.timestamp() if first_ts is not None else None,
        last_ts_epoch_s=last_ts.timestamp() if last_ts is not None else None,
        timestamps=timestamps,
        elapsed_s=elapsed_s,
        markers=markers,
        lat=lat,
        lon=lon,
        gps_valid=gps_valid,
        metrics=metrics,
        extra=extra,
        evap_spike_indices=spike_idxs,
        evap_icing_indices=icing_idxs,
    )


def apply_lateral_offset(
    lat: np.ndarray,
    lon: np.ndarray,
    valid: np.ndarray,
    offset_m: float,
) -> Tuple[np.ndarray, np.ndarray]:
    """Shift a GPS track laterally perpendicular to travel direction (useful for overlapping drives)."""
    if abs(offset_m) < 0.01:
        return lat.copy(), lon.copy()

    out_lat = lat.copy()
    out_lon = lon.copy()
    idxs = np.where(valid)[0]
    if len(idxs) < 2:
        return out_lat, out_lon

    for k, i in enumerate(idxs):
        i_prev = idxs[max(0, k - 1)]
        i_next = idxs[min(len(idxs) - 1, k + 1)]
        cos_lat = max(0.15, math.cos(math.radians(float(lat[i]))))
        d_north = (float(lat[i_next]) - float(lat[i_prev])) * 111_320.0
        d_east = (float(lon[i_next]) - float(lon[i_prev])) * 111_320.0 * cos_lat
        norm = math.hypot(d_east, d_north)
        if norm < 0.2:
            continue
        # Right-hand perpendicular vector: (d_north / norm, -d_east / norm)
        east_shift = (d_north / norm) * offset_m
        north_shift = (-d_east / norm) * offset_m
        out_lat[i] = float(lat[i]) + north_shift / 111_320.0
        out_lon[i] = float(lon[i]) + east_shift / (111_320.0 * cos_lat)
    return out_lat, out_lon


def compute_metric_range(drives: Sequence[DriveData], spec: MetricSpec) -> Tuple[float, float]:
    vals: List[np.ndarray] = []
    for d in drives:
        arr = d.metrics.get(spec.key)
        if arr is not None:
            fin = arr[np.isfinite(arr)]
            if len(fin) > 0:
                vals.append(fin)
    if not vals:
        return (spec.vmin if spec.vmin is not None else 0.0, spec.vmax if spec.vmax is not None else 1.0)

    merged = np.concatenate(vals)
    lo = spec.vmin if spec.vmin is not None else float(np.percentile(merged, 2))
    hi = spec.vmax if spec.vmax is not None else float(np.percentile(merged, 98))
    if spec.vmin is None and spec.vmax is None and hi - lo < 1.0:
        mid = 0.5 * (lo + hi)
        lo, hi = mid - 1.0, mid + 1.0
    elif hi <= lo:
        hi = lo + 1.0
    return lo, hi


# ---------------------------------------------------------------------------
# Static PNG Renderer (pure matplotlib + cached Web Mercator slippy tiles)
# ---------------------------------------------------------------------------

OSM_USER_AGENT = "G31-IHKA-Logger/1.1 (+https://github.com/JanKalin/G31-IHKA-Logger)"
MIN_TILE_CACHE_S = 7 * 24 * 3600  # OSM Tile Usage Policy: cache tiles for at least 7 days

BASEMAP_URLS: Dict[str, Tuple[str, str]] = {
    "osm": (
        "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        "© OpenStreetMap contributors",
    ),
}

MERCATOR_R = 6_378_137.0


def lonlat_to_mercator(lon: np.ndarray, lat: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    lat_clipped = np.clip(lat, -85.05112878, 85.05112878)
    x = MERCATOR_R * np.radians(lon)
    y = MERCATOR_R * np.log(np.tan(np.pi / 4.0 + np.radians(lat_clipped) / 2.0))
    return x, y


def mercator_to_tile_xy(mx: float, my: float, zoom: int) -> Tuple[int, int]:
    world = 2.0 * math.pi * MERCATOR_R
    n = 1 << zoom
    tx = int(math.floor(((mx + world / 2.0) / world) * n))
    ty = int(math.floor(((world / 2.0 - my) / world) * n))
    return max(0, min(n - 1, tx)), max(0, min(n - 1, ty))


def tile_bounds_mercator(tx: int, ty: int, zoom: int) -> Tuple[float, float, float, float]:
    world = 2.0 * math.pi * MERCATOR_R
    n = 1 << zoom
    step = world / n
    xmin = -world / 2.0 + tx * step
    xmax = xmin + step
    ymax = world / 2.0 - ty * step
    ymin = ymax - step
    return xmin, xmax, ymin, ymax


def _parse_tile_expiry(headers, now_ts: float) -> float:
    """Compute cache expiry honoring Cache-Control / Expires with a >= 7-day policy floor."""
    cc = (headers.get("Cache-Control") or "").lower()
    m = re.search(r"max-age=(\d+)", cc)
    if m:
        return now_ts + max(MIN_TILE_CACHE_S, int(m.group(1)))
    exp = headers.get("Expires")
    if exp:
        try:
            exp_ts = parsedate_to_datetime(exp).timestamp()
            return max(exp_ts, now_ts + MIN_TILE_CACHE_S)
        except Exception:
            pass
    return now_ts + MIN_TILE_CACHE_S


_OSM_FETCH_SEMAPHORE = threading.Semaphore(2)


def get_tile_cache_dir() -> Path:
    cache_dir = Path(tempfile.gettempdir()) / "ihka_map_tiles_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def fetch_tile_bytes(template: str, zoom: int, tx: int, ty: int, cache_dir: Path) -> Optional[bytes]:
    url = template.format(z=zoom, x=tx, y=ty)
    key = hashlib.sha1(url.encode("utf-8")).hexdigest()
    cache_file = cache_dir / f"{zoom}_{tx}_{ty}_{key[:10]}.png"
    meta_file = cache_dir / f"{zoom}_{tx}_{ty}_{key[:10]}.json"
    png_bytes: Optional[bytes] = None
    meta: Dict[str, object] = {}
    now_ts = time.time()

    if meta_file.exists():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            meta = {}

    if cache_file.exists():
        try:
            cached = cache_file.read_bytes()
            expires_ts = float(meta.get("expires_ts", 0.0) or 0.0)
            if expires_ts == 0.0:
                # Legacy cache entry without metadata: treat as fresh for MIN_TILE_CACHE_S from mtime
                expires_ts = cache_file.stat().st_mtime + MIN_TILE_CACHE_S
            if now_ts < expires_ts:
                png_bytes = cached
        except OSError:
            cached = None
    else:
        cached = None

    if png_bytes is None:
        headers = {"User-Agent": OSM_USER_AGENT}
        if cached is not None:
            if meta.get("etag"):
                headers["If-None-Match"] = str(meta["etag"])
            if meta.get("last_modified"):
                headers["If-Modified-Since"] = str(meta["last_modified"])
        req = urllib.request.Request(url, headers=headers)
        with _OSM_FETCH_SEMAPHORE:
            try:
                with urllib.request.urlopen(req, timeout=8.0) as resp:
                    png_bytes = resp.read()
                    new_meta = {
                        "expires_ts": _parse_tile_expiry(resp.headers, now_ts),
                        "etag": resp.headers.get("ETag"),
                        "last_modified": resp.headers.get("Last-Modified"),
                    }
                try:
                    cache_file.write_bytes(png_bytes)
                    meta_file.write_text(json.dumps(new_meta), encoding="utf-8")
                except OSError:
                    pass
            except urllib.error.HTTPError as e:
                if e.code == 304 and cached is not None:
                    png_bytes = cached
                    meta["expires_ts"] = _parse_tile_expiry(e.headers, now_ts)
                    try:
                        meta_file.write_text(json.dumps(meta), encoding="utf-8")
                    except OSError:
                        pass
                elif cached is not None:
                    png_bytes = cached
                else:
                    return None
            except Exception:
                if cached is not None:
                    png_bytes = cached
                else:
                    return None

    return png_bytes


def fetch_tile_rgba(template: str, zoom: int, tx: int, ty: int, cache_dir: Path) -> Optional[np.ndarray]:
    import matplotlib.image as mpimg

    png_bytes = fetch_tile_bytes(template, zoom, tx, ty, cache_dir)
    if png_bytes is None:
        return None
    try:
        return mpimg.imread(io.BytesIO(png_bytes), format="png")
    except Exception:
        return None


def fetch_basemap_mosaic(
    xmin: float,
    xmax: float,
    ymin: float,
    ymax: float,
    basemap: str,
) -> Tuple[Optional[np.ndarray], Optional[Tuple[float, float, float, float]], str]:
    if basemap == "none" or basemap not in BASEMAP_URLS:
        return None, None, ""

    template, attribution = BASEMAP_URLS[basemap]
    cache_dir = get_tile_cache_dir()

    # Pick highest zoom level with at most ~25 tiles (5x5 grid) for crisp detail & polite bandwidth
    chosen_z = 11
    for z in range(16, 4, -1):
        tx0, ty0 = mercator_to_tile_xy(xmin, ymax, z)
        tx1, ty1 = mercator_to_tile_xy(xmax, ymin, z)
        nx = tx1 - tx0 + 1
        ny = ty1 - ty0 + 1
        if nx * ny <= 25:
            chosen_z = z
            break

    tx0, ty0 = mercator_to_tile_xy(xmin, ymax, chosen_z)
    tx1, ty1 = mercator_to_tile_xy(xmax, ymin, chosen_z)
    nx, ny = tx1 - tx0 + 1, ty1 - ty0 + 1

    tiles: Dict[Tuple[int, int], np.ndarray] = {}
    for tx in range(tx0, tx1 + 1):
        for ty in range(ty0, ty1 + 1):
            img = fetch_tile_rgba(template, chosen_z, tx, ty, cache_dir)
            if img is not None:
                tiles[(tx, ty)] = img

    if not tiles:
        print(f"[!] Could not fetch '{basemap}' basemap tiles (offline?); rendering without map tiles.", file=sys.stderr)
        return None, None, ""

    sample = next(iter(tiles.values()))
    th, tw = sample.shape[0], sample.shape[1]
    mosaic = np.ones((ny * th, nx * tw, 3), dtype=np.float32)

    for (tx, ty), img in tiles.items():
        rgb = img[..., :3]
        if rgb.dtype == np.uint8:
            rgb = rgb.astype(np.float32) / 255.0
        if rgb.ndim == 2:
            rgb = np.stack([rgb, rgb, rgb], axis=-1)
        elif rgb.shape[-1] == 1:
            rgb = np.repeat(rgb, 3, axis=-1)
        r0 = (ty - ty0) * th
        c0 = (tx - tx0) * tw
        h_use = min(th, rgb.shape[0])
        w_use = min(tw, rgb.shape[1])
        mosaic[r0 : r0 + h_use, c0 : c0 + w_use, :] = rgb[:h_use, :w_use, :]

    ex_xmin, _, _, ex_ymax = tile_bounds_mercator(tx0, ty0, chosen_z)
    _, ex_xmax, ex_ymin, _ = tile_bounds_mercator(tx1, ty1, chosen_z)
    return mosaic, (ex_xmin, ex_xmax, ex_ymin, ex_ymax), attribution


def build_matplotlib_cmap(palette_name: str):
    from matplotlib.colors import LinearSegmentedColormap

    stops = PALETTE_STOPS.get(palette_name, PALETTE_STOPS["temp"])
    return LinearSegmentedColormap.from_list(f"ihka_{palette_name}", stops)


def render_static_png(
    drives: Sequence[DriveData],
    metric_key: str,
    png_path: Path,
    basemap: str = "osm",
    offset_m: float = 0.0,
    dpi: int = 200,
) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.collections import LineCollection
    from matplotlib.colors import Normalize
    from matplotlib.lines import Line2D

    spec = METRIC_BY_KEY[metric_key]
    vmin, vmax = compute_metric_range(drives, spec)
    cmap = build_matplotlib_cmap(spec.palette)
    norm = Normalize(vmin=vmin, vmax=vmax)
    is_dark = False

    # Collect shifted Mercator coordinates across all drives
    all_x: List[np.ndarray] = []
    all_y: List[np.ndarray] = []
    drive_xy: List[Tuple[np.ndarray, np.ndarray]] = []
    n_drives = len(drives)

    for idx, d in enumerate(drives):
        shift = (idx - (n_drives - 1) / 2.0) * offset_m if n_drives > 1 else 0.0
        o_lat, o_lon = apply_lateral_offset(d.lat, d.lon, d.gps_valid, shift)
        mx, my = lonlat_to_mercator(
            np.where(d.gps_valid, o_lon, 0.0),
            np.where(d.gps_valid, o_lat, 0.0),
        )
        drive_xy.append((mx, my))
        all_x.append(mx[d.gps_valid])
        all_y.append(my[d.gps_valid])

    cat_x = np.concatenate(all_x)
    cat_y = np.concatenate(all_y)
    xmin, xmax = float(np.min(cat_x)), float(np.max(cat_x))
    ymin, ymax = float(np.min(cat_y)), float(np.max(cat_y))

    span_x = max(xmax - xmin, 300.0)
    span_y = max(ymax - ymin, 300.0)
    cx, cy = 0.5 * (xmin + xmax), 0.5 * (ymin + ymax)
    pad_x = max(span_x * 0.14, 100.0)
    pad_y = max(span_y * 0.14, 100.0)
    # Keep a reasonable aspect ratio (~16:10 max) so long straight highways still show map context
    half_x = max(span_x / 2.0 + pad_x, (span_y / 2.0 + pad_y) * 0.75)
    half_y = max(span_y / 2.0 + pad_y, (span_x / 2.0 + pad_x) * 0.55)
    xmin, xmax = cx - half_x, cx + half_x
    ymin, ymax = cy - half_y, cy + half_y

    mosaic, extent, attribution = fetch_basemap_mosaic(xmin, xmax, ymin, ymax, basemap)

    bg_fig = "#101418" if is_dark else "#ffffff"
    bg_ax = "#161c22" if is_dark else "#eef2f6"
    fg_txt = "#e6edf3" if is_dark else "#1a2027"
    casing_default = "#0b0f14" if is_dark else "#202730"

    fig, ax = plt.subplots(figsize=(12.5, 8.6), facecolor=bg_fig)
    ax.set_facecolor(bg_ax)

    if mosaic is not None and extent is not None:
        ax.imshow(mosaic, extent=extent, origin="upper", interpolation="bilinear", zorder=1)
    else:
        ax.grid(True, color="#2d3844" if is_dark else "#cbd5e1", alpha=0.5, ls="--")

    hot_plotted = False
    cold_plotted = False
    icing_plotted = False
    summary_lines: List[str] = []

    for idx, d in enumerate(drives):
        mx, my = drive_xy[idx]
        vals = d.metrics.get(spec.key, np.full(d.n_rows, np.nan))
        valid_idxs = np.where(d.gps_valid)[0]

        segs: List[List[Tuple[float, float]]] = []
        seg_vals: List[float] = []
        gap_segs: List[List[Tuple[float, float]]] = []

        for a, b in zip(valid_idxs[:-1], valid_idxs[1:]):
            dt = float(d.elapsed_s[b] - d.elapsed_s[a])
            step_m = haversine_m(float(d.lat[a]), float(d.lon[a]), float(d.lat[b]), float(d.lon[b]))
            pt_a = (float(mx[a]), float(my[a]))
            pt_b = (float(mx[b]), float(my[b]))
            if dt > 20.0 or step_m > 1500.0:
                gap_segs.append([pt_a, pt_b])
            else:
                va, vb = float(vals[a]), float(vals[b])
                if math.isfinite(va) and math.isfinite(vb):
                    segs.append([pt_a, pt_b])
                    seg_vals.append(0.5 * (va + vb))
                elif math.isfinite(va):
                    segs.append([pt_a, pt_b])
                    seg_vals.append(va)
                elif math.isfinite(vb):
                    segs.append([pt_a, pt_b])
                    seg_vals.append(vb)
                else:
                    gap_segs.append([pt_a, pt_b])

        if gap_segs:
            lc_gap = LineCollection(
                gap_segs,
                colors="#78909c",
                linewidths=2.0,
                linestyles="dashed",
                alpha=0.75,
                zorder=2,
            )
            ax.add_collection(lc_gap)

        if segs:
            # High-contrast casing (uses distinct per-drive outline color when overlaying >1 drive)
            casing_color = d.color if n_drives > 1 else casing_default
            casing_w = 6.2 if n_drives > 1 else 5.8
            lc_casing = LineCollection(
                segs,
                colors=casing_color,
                linewidths=casing_w,
                capstyle="round",
                joinstyle="round",
                alpha=0.92,
                zorder=3 + idx * 0.1,
            )
            ax.add_collection(lc_casing)

            lc = LineCollection(
                segs,
                cmap=cmap,
                norm=norm,
                linewidths=3.4,
                capstyle="round",
                joinstyle="round",
                zorder=4 + idx * 0.1,
            )
            lc.set_array(np.array(seg_vals, dtype=float))
            ax.add_collection(lc)

        # Start & End markers
        s0, s1 = int(valid_idxs[0]), int(valid_idxs[-1])
        ax.scatter(
            [mx[s0]], [my[s0]],
            s=75, marker="o", facecolor="#2e7d32", edgecolor="#ffffff", linewidth=1.6, zorder=8,
        )
        ax.scatter(
            [mx[s1]], [my[s1]],
            s=75, marker="s", facecolor="#c62828", edgecolor="#ffffff", linewidth=1.6, zorder=8,
        )
        if n_drives > 1:
            ax.annotate(
                f"#{idx + 1}",
                (mx[s0], my[s0]),
                textcoords="offset points",
                xytext=(6, 6),
                fontsize=8.5,
                fontweight="bold",
                color="#0e1318",
                bbox=dict(boxstyle="round,pad=0.2", fc=d.color, ec="#101418", lw=0.8),
                zorder=9,
            )

        # HOT_SWING / COLD_SWING markers
        for i in valid_idxs:
            tag = d.markers[i]
            if not tag:
                continue
            is_hot = "HOT" in tag.upper()
            ax.scatter(
                [mx[i]], [my[i]],
                s=115,
                marker="^" if is_hot else "v",
                facecolor="#ff5722" if is_hot else "#0288d1",
                edgecolor="#ffffff",
                linewidth=1.5,
                zorder=10,
            )
            if is_hot:
                hot_plotted = True
            else:
                cold_plotted = True

        # Evap icing entry pins when viewing evap_c
        if spec.key == "evap_c" and d.evap_icing_indices:
            ax.scatter(
                [mx[i] for i in d.evap_icing_indices],
                [my[i] for i in d.evap_icing_indices],
                s=65,
                marker="D",
                facecolor="#d500f9",
                edgecolor="#ffffff",
                linewidth=1.1,
                zorder=9,
            )
            icing_plotted = True

        fin = vals[np.isfinite(vals)]
        if len(fin) > 0:
            stats = f"min {np.min(fin):.1f} / avg {np.mean(fin):.1f} / max {np.max(fin):.1f}{spec.unit}"
        else:
            stats = "no data"
        prefix = f"#{idx + 1} " if n_drives > 1 else ""
        summary_lines.append(
            f"{prefix}{d.name}  ({d.distance_km:.1f} km, {d.duration_s / 60.0:.1f} min) · {stats}"
        )

    ax.set_xlim(xmin, xmax)
    ax.set_ylim(ymin, ymax)
    ax.set_aspect("equal", adjustable="box")
    ax.set_xticks([])
    ax.set_yticks([])
    for spine in ax.spines.values():
        spine.set_edgecolor("#37474f" if is_dark else "#b0bec5")

    # Scale bar (bottom-left)
    mean_lat = float(np.mean(np.concatenate([d.lat[d.gps_valid] for d in drives])))
    meters_per_mercator = max(0.2, math.cos(math.radians(mean_lat)))
    target_real_m = (xmax - xmin) * meters_per_mercator * 0.18
    nice_steps = [50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000, 50000]
    bar_real_m = min(nice_steps, key=lambda s: abs(s - target_real_m))
    bar_merc = bar_real_m / meters_per_mercator
    bx0 = xmin + (xmax - xmin) * 0.03
    by0 = ymin + (ymax - ymin) * 0.045
    ax.plot([bx0, bx0 + bar_merc], [by0, by0], color=fg_txt, lw=3.0, solid_capstyle="butt", zorder=11)
    bar_lbl = f"{bar_real_m // 1000} km" if bar_real_m >= 1000 else f"{bar_real_m} m"
    ax.text(
        bx0 + bar_merc / 2.0,
        by0 + (ymax - ymin) * 0.015,
        bar_lbl,
        color=fg_txt,
        fontsize=8.5,
        fontweight="bold",
        ha="center",
        va="bottom",
        bbox=dict(boxstyle="round,pad=0.18", fc=bg_fig, ec="none", alpha=0.72),
        zorder=11,
    )

    # Colorbar
    sm = plt.cm.ScalarMappable(cmap=cmap, norm=norm)
    sm.set_array([])
    cbar = fig.colorbar(sm, ax=ax, fraction=0.035, pad=0.018)
    cbar.set_label(f"{spec.label} ({spec.unit})", color=fg_txt, fontsize=10, fontweight="bold")
    cbar.ax.yaxis.set_tick_params(color=fg_txt, labelcolor=fg_txt)

    # Legend
    handles = [
        Line2D([0], [0], marker="o", color="none", markerfacecolor="#2e7d32", markeredgecolor="#fff", markersize=7, label="Start"),
        Line2D([0], [0], marker="s", color="none", markerfacecolor="#c62828", markeredgecolor="#fff", markersize=7, label="End"),
    ]
    if hot_plotted:
        handles.append(Line2D([0], [0], marker="^", color="none", markerfacecolor="#ff5722", markeredgecolor="#fff", markersize=8, label="HOT_SWING"))
    if cold_plotted:
        handles.append(Line2D([0], [0], marker="v", color="none", markerfacecolor="#0288d1", markeredgecolor="#fff", markersize=8, label="COLD_SWING"))
    if icing_plotted:
        handles.append(Line2D([0], [0], marker="D", color="none", markerfacecolor="#d500f9", markeredgecolor="#fff", markersize=7, label="Evap < 2.0°C"))
    if n_drives > 1:
        for idx, d in enumerate(drives):
            handles.append(Line2D([0], [0], color=d.color, lw=4.5, label=f"Drive #{idx + 1}: {d.name}"))
    leg = ax.legend(
        handles=handles,
        loc="upper right",
        framealpha=0.88,
        facecolor=bg_fig,
        edgecolor="#455a64" if is_dark else "#cfd8dc",
        fontsize=8.5,
    )
    for t in leg.get_texts():
        t.set_color(fg_txt)

    # Drive stats footer box
    ax.text(
        0.012,
        0.985,
        "\n".join(summary_lines),
        transform=ax.transAxes,
        va="top",
        ha="left",
        fontsize=8.3,
        family="monospace",
        color=fg_txt,
        bbox=dict(boxstyle="round,pad=0.4", fc=bg_fig, ec="#455a64" if is_dark else "#cfd8dc", alpha=0.88),
        zorder=12,
    )

    if attribution:
        ax.text(
            0.992,
            0.01,
            attribution,
            transform=ax.transAxes,
            va="bottom",
            ha="right",
            fontsize=7.0,
            color="#90a4ae" if is_dark else "#546e7a",
            bbox=dict(boxstyle="round,pad=0.15", fc=bg_fig, ec="none", alpha=0.7),
            zorder=12,
        )

    title_prefix = f"BMW G30/G31 IHKA GPS Map — {spec.label} ({spec.unit})"
    if n_drives > 1:
        title_prefix += f" · {n_drives}-Drive Overlay"
    ax.set_title(title_prefix, color=fg_txt, fontsize=12.5, fontweight="bold", pad=10)

    fig.tight_layout()
    png_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(png_path, dpi=dpi, facecolor=bg_fig)
    plt.close(fig)
    print(f"[+] Saved static PNG map -> {png_path}")


# ---------------------------------------------------------------------------
# Interactive Standalone HTML Generator (Leaflet + linked Canvas strip chart)
# ---------------------------------------------------------------------------

def build_html_payload(
    drives: Sequence[DriveData],
    default_metric: str,
    serve_command: str = "",
) -> dict:
    has_4zone = any(d.zones == 4 for d in drives)

    # Include only metrics that have at least one finite value (or are always useful primary metrics)
    available_metrics = []
    for spec in METRIC_SPECS:
        if spec.rear_only and not has_4zone:
            continue
        has_any = any(
            spec.key in d.metrics and np.any(np.isfinite(d.metrics[spec.key]))
            for d in drives
        )
        if not has_any and spec.key != default_metric:
            continue
        vmin, vmax = compute_metric_range(drives, spec)
        available_metrics.append({
            "key": spec.key,
            "label": spec.label,
            "unit": spec.unit,
            "group": spec.group,
            "palette": spec.palette,
            "vmin": round(vmin, 2),
            "vmax": round(vmax, 2),
        })

    if not any(m["key"] == default_metric for m in available_metrics) and available_metrics:
        default_metric = available_metrics[0]["key"]

    metric_keys = [m["key"] for m in available_metrics]
    extra_keys = ["target_fl_c", "target_fr_c", "ac_on", "auto_flap_l", "ac_bar", "gps_accuracy_m", "dew_point_c"]

    drives_json = []
    for d in drives:
        # Store columnar arrays for compactness & fast JS indexing
        m_dict = {}
        for k in metric_keys:
            arr = d.metrics.get(k)
            if arr is not None:
                m_dict[k] = [clean_num(float(v), 2) for v in arr]
        e_dict = {}
        for k in extra_keys:
            arr = d.extra.get(k)
            if arr is not None:
                e_dict[k] = [clean_num(float(v), 1) for v in arr]

        drives_json.append({
            "index": d.index,
            "name": d.name,
            "shortLabel": d.short_label,
            "fileName": d.file_name,
            "color": d.color,
            "zones": d.zones,
            "nRows": d.n_rows,
            "nGps": d.n_gps,
            "durationS": round(d.duration_s, 1),
            "distanceKm": round(d.distance_km, 2),
            "firstTsS": round(d.first_ts_epoch_s, 3) if d.first_ts_epoch_s is not None else None,
            "lastTsS": round(d.last_ts_epoch_s, 3) if d.last_ts_epoch_s is not None else None,
            "timestamps": d.timestamps,
            "elapsedS": [clean_num(float(v), 2) for v in d.elapsed_s],
            "markers": d.markers,
            "lat": [clean_num(float(v), 6) if ok else None for v, ok in zip(d.lat, d.gps_valid)],
            "lon": [clean_num(float(v), 6) if ok else None for v, ok in zip(d.lon, d.gps_valid)],
            "metrics": m_dict,
            "extra": e_dict,
            "evapSpikes": d.evap_spike_indices,
            "evapIcing": d.evap_icing_indices,
        })

    return {
        "defaultMetric": default_metric,
        "serveCommand": serve_command,
        "metrics": available_metrics,
        "palettes": PALETTE_STOPS,
        "drives": drives_json,
    }


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<meta name="referrer" content="strict-origin-when-cross-origin" />
<title>BMW G30/G31 IHKA GPS Diagnostic Map</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" crossorigin="" />
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" crossorigin=""></script>
<style>
  :root {
    --bg: #0e1318;
    --panel: #161d24;
    --panel2: #1d2630;
    --border: #2a3644;
    --text: #e6edf3;
    --muted: #8fa3b8;
    --accent: #29b6f6;
    --chart-h: 230px;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0; width: 100%; height: 100%;
    background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    overflow: hidden;
  }
  body.resizing, body.resizing * {
    cursor: row-resize !important;
    user-select: none !important;
  }
  .app {
    display: grid;
    grid-template-columns: 325px 1fr;
    grid-template-rows: 1fr 7px var(--chart-h);
    width: 100vw; height: 100vh;
  }
  .sidebar {
    grid-row: 1 / 4;
    background: var(--panel);
    border-right: 1px solid var(--border);
    padding: 12px;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 11px;
  }
  .map-wrap {
    position: relative;
    grid-column: 2; grid-row: 1;
    width: 100%; height: 100%;
    min-height: 0;
  }
  #map { width: 100%; height: 100%; background: #d9e1e8; }

  .splitter {
    grid-column: 2; grid-row: 2;
    background: #1b242e;
    border-top: 1px solid var(--border);
    border-bottom: 1px solid var(--border);
    cursor: row-resize;
    position: relative;
    touch-action: none;
    transition: background 0.12s ease;
  }
  .splitter::after {
    content: "";
    position: absolute;
    left: 50%; top: 50%;
    transform: translate(-50%, -50%);
    width: 44px; height: 3px;
    border-radius: 2px;
    background: #546e7a;
    transition: background 0.12s ease, width 0.12s ease;
  }
  .splitter:hover, body.resizing .splitter {
    background: #233344;
  }
  .splitter:hover::after, body.resizing .splitter::after {
    background: var(--accent);
    width: 68px;
  }

  .chart-wrap {
    grid-column: 2; grid-row: 3;
    background: var(--panel);
    display: flex;
    flex-direction: column;
    padding: 6px 10px 6px 10px;
    min-height: 0;
    overflow: hidden;
  }
  .chart-hdr {
    display: flex; align-items: center; justify-content: space-between;
    font-size: 12px; color: var(--muted); margin-bottom: 4px; gap: 8px; flex-wrap: wrap;
  }
  .chart-legend { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }
  .legend-chip {
    display: inline-flex; align-items: center; gap: 5px;
    padding: 2px 7px; border-radius: 999px;
    background: rgba(14,19,24,0.75); border: 1px solid var(--border);
    color: var(--text); font-size: 11px; cursor: pointer;
    transition: border-color 0.12s ease, background 0.12s ease;
  }
  .legend-chip:hover { border-color: #607d8b; background: #1e2833; }
  .legend-chip.is-map { border-color: var(--accent); background: rgba(41,182,246,0.14); }
  .legend-dot { display: inline-block; width: 10px; height: 3px; border-radius: 2px; flex-shrink: 0; }
  .legend-val { font-family: monospace; color: #fff; font-weight: 600; }
  .map-pill {
    font-size: 9px; font-weight: 700; letter-spacing: 0.4px;
    padding: 1px 4px; border-radius: 3px;
    background: #23303d; color: var(--muted); border: 1px solid var(--border);
    text-transform: uppercase; flex-shrink: 0;
  }
  .map-pill.active {
    background: #0277bd; color: #fff; border-color: var(--accent);
  }
  #stripCanvas { width: 100%; flex: 1; min-height: 0; display: block; cursor: crosshair; }

  h1 { font-size: 15px; margin: 0; color: #fff; letter-spacing: 0.2px; }
  .subtitle { font-size: 11.5px; color: var(--muted); margin-top: 2px; }
  .section {
    background: var(--panel2);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 9px 10px;
  }
  .section-title {
    font-size: 11px; font-weight: 700; text-transform: uppercase;
    letter-spacing: 0.7px; color: var(--muted); margin-bottom: 7px;
    display: flex; justify-content: space-between; align-items: center;
  }
  label.ctrl { display: block; font-size: 12px; color: var(--text); margin-bottom: 6px; }
  select, button, input[type="range"] { font-family: inherit; }
  select {
    width: 100%; padding: 6px 8px; border-radius: 6px;
    background: var(--bg); color: var(--text); border: 1px solid var(--border);
    font-size: 12px; margin-top: 3px;
  }
  .btn-row { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 6px; }
  button.sm {
    background: #23303d; color: var(--text); border: 1px solid var(--border);
    border-radius: 5px; padding: 4px 8px; font-size: 11.5px; cursor: pointer;
  }
  button.sm:hover { background: #2d3e4f; }
  button.sm.active { background: #0277bd; border-color: #29b6f6; color: #fff; }

  .dataset-list { display: flex; flex-direction: column; gap: 5px; margin-bottom: 6px; }
  .dataset-row {
    display: flex; align-items: center; gap: 6px;
    padding: 5px 6px; border-radius: 6px;
    background: rgba(14,19,24,0.7); border: 1px solid var(--border);
    font-size: 11.5px; cursor: pointer;
    transition: border-color 0.12s ease, background 0.12s ease;
  }
  .dataset-row:hover { border-color: #4f6478; }
  .dataset-row.is-map { border-color: var(--accent); background: rgba(41,182,246,0.1); }
  .dataset-bar { width: 4px; height: 18px; border-radius: 2px; flex-shrink: 0; }
  .dataset-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text); }
  .dataset-val { font-family: monospace; font-size: 11px; color: #fff; font-weight: 600; flex-shrink: 0; }
  .dataset-rm {
    background: transparent; border: none; color: var(--muted);
    font-size: 14px; line-height: 1; padding: 0 3px; cursor: pointer; flex-shrink: 0;
  }
  .dataset-rm:hover { color: #ff5252; }

  .check-row {
    display: flex; align-items: center; gap: 6px; font-size: 12px;
    margin: 4px 0; cursor: pointer; user-select: none;
  }
  .drive-item {
    border: 1px solid var(--border); border-radius: 6px;
    padding: 6px 7px; margin-bottom: 6px; background: rgba(14,19,24,0.65);
  }
  .drive-item.active-drive { border-color: var(--accent); background: rgba(41,182,246,0.08); }
  .drive-top { display: flex; align-items: center; gap: 6px; font-size: 12px; font-weight: 600; }
  .swatch { width: 11px; height: 11px; border-radius: 3px; flex-shrink: 0; border: 1px solid rgba(255,255,255,0.5); }
  .drive-meta { font-size: 11px; color: var(--muted); margin: 3px 0 4px 22px; }
  .drive-actions { display: flex; gap: 4px; margin-left: 22px; }

  .colorbar {
    height: 12px; border-radius: 4px; border: 1px solid var(--border); margin: 6px 0 3px 0;
  }
  .cbar-labels { display: flex; justify-content: space-between; font-size: 11px; color: var(--muted); font-family: monospace; }

  .hud-grid {
    display: grid; grid-template-columns: 1fr 1fr; gap: 5px;
    font-size: 11.5px;
  }
  .hud-cell {
    background: var(--bg); border: 1px solid var(--border);
    border-radius: 5px; padding: 4px 6px;
  }
  .hud-k { font-size: 10px; color: var(--muted); }
  .hud-v { font-size: 12.5px; font-weight: 700; font-family: monospace; color: #fff; }

  .map-floating-legend {
    position: absolute; bottom: 14px; left: 14px; z-index: 600;
    background: rgba(14,19,24,0.88); border: 1px solid var(--border);
    border-radius: 7px; padding: 7px 10px; font-size: 11.5px; min-width: 210px;
    backdrop-filter: blur(4px); pointer-events: none;
  }
  .map-tile-status {
    position: absolute; top: 12px; right: 12px; z-index: 650;
    background: rgba(183,28,28,0.94); color: #fff; border: 1px solid #ef9a9a;
    border-radius: 6px; padding: 8px 11px; font-size: 11.5px; max-width: 540px;
    display: none; box-shadow: 0 2px 10px rgba(0,0,0,0.45);
    user-select: text; line-height: 1.4;
  }
  .map-tile-status code {
    display: block; margin-top: 5px; padding: 5px 7px;
    background: rgba(0,0,0,0.35); border-radius: 4px;
    font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
    font-size: 11px; word-break: break-all; color: #ffebee;
  }
  @media (max-width: 860px) {
    .app { grid-template-columns: 1fr; grid-template-rows: auto 1fr 7px var(--chart-h); }
    .sidebar { grid-row: 1; max-height: 220px; border-right: none; border-bottom: 1px solid var(--border); }
    .map-wrap { grid-column: 1; grid-row: 2; }
    .splitter { grid-column: 1; grid-row: 3; }
    .chart-wrap { grid-column: 1; grid-row: 4; }
  }
</style>
</head>
<body>
<div class="app">
  <aside class="sidebar">
    <div>
      <h1>BMW G30/G31 IHKA GPS Map</h1>
      <div class="subtitle" id="headerSub"></div>
    </div>

    <div class="section">
      <div class="section-title">
        <span>Graph Datasets &amp; Map Color</span>
        <span style="font-size:10px;font-weight:400;text-transform:none;letter-spacing:0;">Click row for Map</span>
      </div>
      <div class="dataset-list" id="graphDatasetList"></div>
      <select id="addMetricSelect"></select>
      <div class="btn-row">
        <button class="sm active" id="modeMetricBtn">Color by Metric</button>
        <button class="sm" id="modeDriveBtn">Color by Drive</button>
      </div>
      <div id="colorbarWrap">
        <div class="colorbar" id="sidebarColorbar"></div>
        <div class="cbar-labels"><span id="cbarMin"></span><span id="cbarMid"></span><span id="cbarMax"></span></div>
      </div>
      <label class="ctrl" style="margin-top:8px;">
        Basemap
        <select id="basemapSelect">
          <option value="esri" selected>Esri World Imagery (Satellite)</option>
          <option value="osm">OpenStreetMap</option>
        </select>
      </label>
      <label class="ctrl" id="offsetWrap" style="margin-top:6px; display:none;">
        Multi-drive lane offset: <strong id="offsetLbl">0 m</strong>
        <input type="range" id="offsetSlider" min="0" max="30" step="5" value="0" style="width:100%;" />
      </label>
    </div>

    <div class="section">
      <div class="section-title">
        <span>Drives (<span id="driveCount">0</span>)</span>
        <span>
          <button class="sm" id="showAllBtn">All</button>
          <button class="sm" id="fitAllBtn">Fit</button>
        </span>
      </div>
      <div id="driveList"></div>
    </div>

    <div class="section">
      <div class="section-title">Overlay Pins</div>
      <label class="check-row"><input type="checkbox" id="chkEvents" checked /> HOT_SWING / COLD_SWING markers</label>
      <label class="check-row"><input type="checkbox" id="chkIcing" checked /> Evap &lt; 2.0°C icing entries</label>
      <label class="check-row"><input type="checkbox" id="chkSpikes" /> Evap dT/dt glitch spikes</label>
      <label class="check-row"><input type="checkbox" id="chkEndpoints" checked /> Start / End pins</label>
    </div>

    <div class="section">
      <div class="section-title">
        <span>Sample Inspector</span>
        <span id="hudDriveTag" style="font-size:10px;color:var(--accent);"></span>
      </div>
      <div id="hudTime" style="font-size:11px;color:var(--muted);margin-bottom:6px;">Hover chart or click route…</div>
      <div class="hud-grid" id="hudGrid"></div>
    </div>
  </aside>

  <main class="map-wrap">
    <div id="map"></div>
    <div class="map-tile-status" id="tileStatus"></div>
    <div class="map-floating-legend" id="floatingLegend">
      <div id="flTitle" style="font-weight:700;margin-bottom:3px;"></div>
      <div class="colorbar" id="flBar" style="height:9px;margin:3px 0;"></div>
      <div class="cbar-labels"><span id="flMin"></span><span id="flMid"></span><span id="flMax"></span></div>
    </div>
  </main>

  <div class="splitter" id="mapChartSplitter" title="Drag to resize map &amp; graph (double-click to reset)" role="separator" aria-orientation="horizontal"></div>

  <section class="chart-wrap">
    <div class="chart-hdr">
      <strong id="chartDriveName"></strong>
      <div class="chart-legend" id="chartLegend"></div>
    </div>
    <canvas id="stripCanvas"></canvas>
  </section>
</div>

<script>
const PAYLOAD = __PAYLOAD_JSON__;

const OSM_APP_ID = "G31-IHKA-Logger/1.1 (+https://github.com/JanKalin/G31-IHKA-Logger)";
const LOCAL_OSM_PROXY = null;
const OSM_ATTRIBUTION = '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> contributors &middot; <a href="https://www.openstreetmap.org/fixthemap" target="_blank" rel="noopener">Report a map issue</a>';

// OSM Tile Usage Policy compliant layer:
// - When served via plot_ihka_map.py --open / --serve: uses same-origin LOCAL_OSM_PROXY backed by
//   Python's policy-compliant 7-day disk cache + User-Agent (immune to browser file:// CORS/privacy blocks).
// - Over external http(s): uses standard <img> tiles with referrerPolicy="strict-origin-when-cross-origin".
// - Over file:// directly: uses fetch() with X-Requested-With app identification, keeping blob URLs alive until tileunload.
let _osmTileLoaded = false;
function _escapeHtml(s) {
  return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}
function _showTileStatus(msg, cmd = "") {
  const el = document.getElementById("tileStatus");
  if (!el) return;
  if (!msg) { el.style.display = "none"; el.innerHTML = ""; return; }
  el.innerHTML = _escapeHtml(msg) + (cmd ? `<code>${_escapeHtml(cmd)}</code>` : "");
  el.style.display = "block";
}
function _showOsmServeHint() {
  const cmd = PAYLOAD.serveCommand || "python plot_ihka_map.py <log.csv> --open";
  _showTileStatus(
    "OpenStreetMap requires the local tile server when opened directly from disk. Run:",
    cmd
  );
}

const OsmPolicyTileLayer = L.TileLayer.extend({
  createTile: function (coords, done) {
    if (window.location.protocol !== "file:") {
      return L.TileLayer.prototype.createTile.call(this, coords, done);
    }
    const tile = document.createElement("img");
    tile.alt = "";
    tile.setAttribute("role", "presentation");
    const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    tile._abortCtrl = ctrl;
    tile._objUrl = null;
    const tileUrl = this.getTileUrl(coords);

    fetch(tileUrl, {
      mode: "cors",
      credentials: "omit",
      headers: { "X-Requested-With": OSM_APP_ID },
      signal: ctrl ? ctrl.signal : undefined,
    })
      .then(res => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.blob();
      })
      .then(blob => {
        if (ctrl && ctrl.signal.aborted) return;
        const objUrl = URL.createObjectURL(blob);
        tile._objUrl = objUrl;
        tile.onload = () => {
          _osmTileLoaded = true;
          _showTileStatus("");
          done(null, tile);
        };
        tile.onerror = (err) => {
          if (tile._objUrl) {
            URL.revokeObjectURL(tile._objUrl);
            tile._objUrl = null;
          }
          done(err, tile);
        };
        tile.src = objUrl;
      })
      .catch(err => {
        if (err && err.name === "AbortError") return;
        console.warn("[IHKA Map] OSM tile fetch failed:", tileUrl, err);
        if (!_osmTileLoaded) {
          _showOsmServeHint();
        }
        done(err, tile);
      });
    return tile;
  },
});

const osmLayer = LOCAL_OSM_PROXY
  ? L.tileLayer(LOCAL_OSM_PROXY, { maxZoom: 19, attribution: OSM_ATTRIBUTION })
  : new OsmPolicyTileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 19,
      referrerPolicy: "strict-origin-when-cross-origin",
      attribution: OSM_ATTRIBUTION,
    });
osmLayer.on("tileunload", (e) => {
  if (!e.tile) return;
  if (e.tile._abortCtrl) {
    e.tile._abortCtrl.abort();
    e.tile._abortCtrl = null;
  }
  if (e.tile._objUrl) {
    URL.revokeObjectURL(e.tile._objUrl);
    e.tile._objUrl = null;
  }
});

const BASEMAPS = {
  "osm": osmLayer,
  "esri": L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}", {
    maxZoom: 18,
    attribution: "Tiles &copy; Esri",
  }),
};

const SERIES_PALETTE = [
  "#29b6f6",
  "#ffb300",
  "#ef5350",
  "#66bb6a",
  "#ce93d8",
  "#ff7043",
  "#26c6da",
  "#d4e157",
  "#f48fb1",
  "#ffffff",
];

const state = {
  metricKey: PAYLOAD.defaultMetric,
  graphMetrics: [PAYLOAD.defaultMetric],
  seriesColors: { [PAYLOAD.defaultMetric]: SERIES_PALETTE[0] },
  colorMode: "metric", // "metric" | "drive"
  basemap: "esri",
  offsetM: 0,
  visible: PAYLOAD.drives.map(() => true),
  activeDriveIdx: 0,
  activeSampleIdx: null,
  lastTimeline: null,
  showEvents: true,
  showIcing: true,
  showSpikes: false,
  showEndpoints: true,
};

function getSeriesColor(key) {
  if (state.seriesColors[key]) return state.seriesColors[key];
  const used = new Set(state.graphMetrics.map(k => state.seriesColors[k]).filter(Boolean));
  const next = SERIES_PALETTE.find(c => !used.has(c)) || SERIES_PALETTE[state.graphMetrics.length % SERIES_PALETTE.length];
  state.seriesColors[key] = next;
  return next;
}

function metricSpecByKey(key) {
  return PAYLOAD.metrics.find(m => m.key === key) || PAYLOAD.metrics[0];
}

function currentMetricSpec() {
  return metricSpecByKey(state.metricKey);
}

function addGraphMetric(key, makeMapColor = false) {
  if (!PAYLOAD.metrics.some(m => m.key === key)) return;
  if (!state.graphMetrics.includes(key)) {
    state.graphMetrics.push(key);
    getSeriesColor(key);
  }
  if (makeMapColor) {
    state.metricKey = key;
  }
  refreshMetricUi();
}

function removeGraphMetric(key) {
  if (state.graphMetrics.length <= 1) return;
  state.graphMetrics = state.graphMetrics.filter(k => k !== key);
  if (state.metricKey === key) {
    state.metricKey = state.graphMetrics[0];
  }
  refreshMetricUi();
}

function setMapColorMetric(key) {
  if (!state.graphMetrics.includes(key)) {
    state.graphMetrics.push(key);
    getSeriesColor(key);
  }
  state.metricKey = key;
  refreshMetricUi();
}

function refreshMetricUi() {
  renderDatasetList();
  populateAddMetricSelect();
  updateColorbar();
  redrawMap();
  drawStripChart();
}

const map = L.map("map", { preferCanvas: true, zoomControl: true });
let activeTileLayer = BASEMAPS[state.basemap].addTo(map);
const routeLayerGroup = L.layerGroup().addTo(map);
const pinLayerGroup = L.layerGroup().addTo(map);

const cursorMarker = L.circleMarker([0, 0], {
  radius: 8, color: "#ffffff", weight: 2.5, fillColor: "#ffeb3b", fillOpacity: 0.95, interactive: false
});
let cursorAdded = false;

// --- Color interpolation ---
function hexToRgb(hex) {
  const v = parseInt(hex.slice(1), 16);
  return [(v >> 16) & 255, (v >> 8) & 255, v & 255];
}

function samplePalette(paletteName, t) {
  const stops = PAYLOAD.palettes[paletteName] || PAYLOAD.palettes.temp;
  const x = Math.max(0, Math.min(1, t));
  for (let i = 0; i < stops.length - 1; i++) {
    const [p0, c0] = stops[i];
    const [p1, c1] = stops[i + 1];
    if (x >= p0 && x <= p1) {
      const f = (p1 === p0) ? 0 : (x - p0) / (p1 - p0);
      const a = hexToRgb(c0), b = hexToRgb(c1);
      const r = Math.round(a[0] + (b[0] - a[0]) * f);
      const g = Math.round(a[1] + (b[1] - a[1]) * f);
      const bl = Math.round(a[2] + (b[2] - a[2]) * f);
      return `rgb(${r},${g},${bl})`;
    }
  }
  return stops[stops.length - 1][1];
}

function cssGradient(paletteName) {
  const stops = PAYLOAD.palettes[paletteName] || PAYLOAD.palettes.temp;
  return "linear-gradient(to right, " + stops.map(([p, c]) => `${c} ${(p * 100).toFixed(0)}%`).join(", ") + ")";
}

function haversineM(lat1, lon1, lat2, lon2) {
  const R = 6371000;
  const toRad = Math.PI / 180;
  const dLat = (lat2 - lat1) * toRad;
  const dLon = (lon2 - lon1) * toRad;
  const a = Math.sin(dLat / 2) ** 2 + Math.cos(lat1 * toRad) * Math.cos(lat2 * toRad) * Math.sin(dLon / 2) ** 2;
  return 2 * R * Math.asin(Math.min(1, Math.sqrt(a)));
}

function shiftedCoords(drive, offsetM) {
  const n = drive.nRows;
  const outLat = drive.lat.slice();
  const outLon = drive.lon.slice();
  if (Math.abs(offsetM) < 0.01) return { lat: outLat, lon: outLon };
  const valid = [];
  for (let i = 0; i < n; i++) if (drive.lat[i] !== null && drive.lon[i] !== null) valid.push(i);
  if (valid.length < 2) return { lat: outLat, lon: outLon };
  for (let k = 0; k < valid.length; k++) {
    const i = valid[k];
    const i0 = valid[Math.max(0, k - 1)];
    const i1 = valid[Math.min(valid.length - 1, k + 1)];
    const cosLat = Math.max(0.15, Math.cos(drive.lat[i] * Math.PI / 180));
    const dn = (drive.lat[i1] - drive.lat[i0]) * 111320;
    const de = (drive.lon[i1] - drive.lon[i0]) * 111320 * cosLat;
    const norm = Math.hypot(de, dn);
    if (norm < 0.2) continue;
    outLat[i] = drive.lat[i] + ((-de / norm) * offsetM) / 111320;
    outLon[i] = drive.lon[i] + ((dn / norm) * offsetM) / (111320 * cosLat);
  }
  return { lat: outLat, lon: outLon };
}

function driveOffsetFor(idx) {
  if (PAYLOAD.drives.length <= 1 || state.offsetM === 0) return 0;
  return (idx - (PAYLOAD.drives.length - 1) / 2) * state.offsetM;
}

// --- Movable splitter between map and graph ---
function initSplitter() {
  const splitter = document.getElementById("mapChartSplitter");
  const root = document.documentElement;
  const STORAGE_KEY = "ihka_map_chart_height_px";
  const DEFAULT_H = 230;

  const clampHeight = (h) => {
    const minH = 100;
    const maxH = Math.max(160, window.innerHeight - 170);
    return Math.round(Math.max(minH, Math.min(maxH, h)));
  };

  const applyHeight = (h, persist = false) => {
    const clamped = clampHeight(h);
    root.style.setProperty("--chart-h", `${clamped}px`);
    map.invalidateSize({ animate: false });
    drawStripChart();
    if (persist) {
      try { localStorage.setItem(STORAGE_KEY, String(clamped)); } catch (_) {}
    }
  };

  try {
    const saved = parseInt(localStorage.getItem(STORAGE_KEY) || "", 10);
    if (Number.isFinite(saved) && saved >= 100) {
      root.style.setProperty("--chart-h", `${clampHeight(saved)}px`);
    }
  } catch (_) {}

  let dragging = false;
  splitter.addEventListener("pointerdown", (ev) => {
    dragging = true;
    document.body.classList.add("resizing");
    splitter.setPointerCapture(ev.pointerId);
    ev.preventDefault();
  });
  splitter.addEventListener("pointermove", (ev) => {
    if (!dragging) return;
    applyHeight(window.innerHeight - ev.clientY, false);
  });
  const endDrag = (ev) => {
    if (!dragging) return;
    dragging = false;
    document.body.classList.remove("resizing");
    if (ev && ev.pointerId !== undefined) {
      try { splitter.releasePointerCapture(ev.pointerId); } catch (_) {}
    }
    const cur = parseInt(getComputedStyle(root).getPropertyValue("--chart-h"), 10) || DEFAULT_H;
    applyHeight(cur, true);
  };
  splitter.addEventListener("pointerup", endDrag);
  splitter.addEventListener("pointercancel", endDrag);
  splitter.addEventListener("dblclick", () => applyHeight(DEFAULT_H, true));
}

// --- Sidebar Graph Datasets & Map Color UI ---
function populateAddMetricSelect() {
  const sel = document.getElementById("addMetricSelect");
  sel.innerHTML = "";
  const ph = document.createElement("option");
  ph.value = "";
  ph.textContent = "+ Add dataset to graph…";
  ph.selected = true;
  sel.appendChild(ph);

  const groups = {};
  for (const m of PAYLOAD.metrics) {
    if (!groups[m.group]) groups[m.group] = [];
    groups[m.group].push(m);
  }
  for (const [grp, items] of Object.entries(groups)) {
    const og = document.createElement("optgroup");
    og.label = grp;
    for (const m of items) {
      const opt = document.createElement("option");
      opt.value = m.key;
      const on = state.graphMetrics.includes(m.key);
      opt.textContent = `${on ? "✓ " : ""}${m.label} (${m.unit})`;
      og.appendChild(opt);
    }
    sel.appendChild(og);
  }
}

function renderDatasetList() {
  const container = document.getElementById("graphDatasetList");
  const d = PAYLOAD.drives[state.activeDriveIdx];
  const idx = state.activeSampleIdx;
  container.innerHTML = "";

  for (const key of state.graphMetrics) {
    const spec = metricSpecByKey(key);
    const clr = getSeriesColor(key);
    const isMap = key === state.metricKey;
    const val = (d && idx !== null && idx !== undefined) ? d.metrics[key]?.[idx] : null;

    const row = document.createElement("div");
    row.className = "dataset-row" + (isMap ? " is-map" : "");
    row.title = isMap ? "Currently driving map route color" : "Click to use this dataset for map route color";
    row.innerHTML = `
      <span class="dataset-bar" style="background:${clr};"></span>
      <span class="map-pill ${isMap ? "active" : ""}">${isMap ? "MAP" : "set"}</span>
      <span class="dataset-name">${spec.label}</span>
      <span class="dataset-val" data-dval="${key}">${fmtVal(val, spec.unit)}</span>
      ${state.graphMetrics.length > 1 ? `<button class="dataset-rm" data-rm="${key}" title="Remove from graph">&times;</button>` : ""}
    `;
    row.addEventListener("click", (ev) => {
      if (ev.target && ev.target.dataset && ev.target.dataset.rm) return;
      setMapColorMetric(key);
    });
    const rmBtn = row.querySelector("button[data-rm]");
    if (rmBtn) {
      rmBtn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        removeGraphMetric(key);
      });
    }
    container.appendChild(row);
  }
}

function updateDatasetReadouts() {
  const d = PAYLOAD.drives[state.activeDriveIdx];
  const idx = state.activeSampleIdx;
  for (const key of state.graphMetrics) {
    const spec = metricSpecByKey(key);
    const val = (d && idx !== null && idx !== undefined) ? d.metrics[key]?.[idx] : null;
    const txt = fmtVal(val, spec.unit);
    const el = document.querySelector(`[data-dval="${key}"]`);
    if (el) el.textContent = txt;
  }
}

// --- Populate UI controls ---
function initUi() {
  const totalKm = PAYLOAD.drives.reduce((s, d) => s + d.distanceKm, 0);
  const totalRows = PAYLOAD.drives.reduce((s, d) => s + d.nRows, 0);
  document.getElementById("headerSub").textContent =
    `${PAYLOAD.drives.length} drive${PAYLOAD.drives.length > 1 ? "s" : ""} · ${totalKm.toFixed(1)} km · ${totalRows} samples`;
  document.getElementById("driveCount").textContent = PAYLOAD.drives.length;

  populateAddMetricSelect();
  renderDatasetList();

  const addSel = document.getElementById("addMetricSelect");
  addSel.addEventListener("change", () => {
    const k = addSel.value;
    if (!k) return;
    if (state.graphMetrics.includes(k)) {
      setMapColorMetric(k);
    } else {
      addGraphMetric(k, false);
    }
    addSel.value = "";
  });

  document.getElementById("modeMetricBtn").addEventListener("click", () => setColorMode("metric"));
  document.getElementById("modeDriveBtn").addEventListener("click", () => setColorMode("drive"));

  const bSel = document.getElementById("basemapSelect");
  bSel.value = state.basemap;
  bSel.addEventListener("change", () => {
    state.basemap = bSel.value;
    _showTileStatus("");
    if (state.basemap === "osm" && !LOCAL_OSM_PROXY && window.location.protocol === "file:") {
      _showOsmServeHint();
    }
    map.removeLayer(activeTileLayer);
    activeTileLayer = BASEMAPS[state.basemap].addTo(map);
  });

  if (PAYLOAD.drives.length > 1) {
    document.getElementById("offsetWrap").style.display = "block";
    const slider = document.getElementById("offsetSlider");
    slider.addEventListener("input", () => {
      state.offsetM = parseFloat(slider.value);
      document.getElementById("offsetLbl").textContent = `${state.offsetM} m`;
      redrawMap();
      updateCursorOnMap();
    });
  }

  document.getElementById("showAllBtn").addEventListener("click", () => {
    state.visible = state.visible.map(() => true);
    renderDriveList();
    redrawMap();
    drawStripChart();
  });
  document.getElementById("fitAllBtn").addEventListener("click", fitVisibleBounds);

  document.getElementById("chkEvents").addEventListener("change", e => { state.showEvents = e.target.checked; redrawMap(); });
  document.getElementById("chkIcing").addEventListener("change", e => { state.showIcing = e.target.checked; redrawMap(); });
  document.getElementById("chkSpikes").addEventListener("change", e => { state.showSpikes = e.target.checked; redrawMap(); });
  document.getElementById("chkEndpoints").addEventListener("change", e => { state.showEndpoints = e.target.checked; redrawMap(); });

  initSplitter();
  renderDriveList();
  updateColorbar();
  redrawMap();
  fitVisibleBounds();
  selectSample(0, firstValidGpsIndex(PAYLOAD.drives[0]));
  map.invalidateSize({ animate: false });
}

function setColorMode(mode) {
  state.colorMode = mode;
  document.getElementById("modeMetricBtn").classList.toggle("active", mode === "metric");
  document.getElementById("modeDriveBtn").classList.toggle("active", mode === "drive");
  document.getElementById("colorbarWrap").style.display = mode === "metric" ? "block" : "none";
  document.getElementById("floatingLegend").style.display = mode === "metric" ? "block" : "none";
  redrawMap();
}

function updateColorbar() {
  const spec = currentMetricSpec();
  const grad = cssGradient(spec.palette);
  const mid = ((spec.vmin + spec.vmax) / 2).toFixed(1);
  document.getElementById("sidebarColorbar").style.background = grad;
  document.getElementById("cbarMin").textContent = `${spec.vmin}${spec.unit}`;
  document.getElementById("cbarMid").textContent = `${mid}${spec.unit}`;
  document.getElementById("cbarMax").textContent = `${spec.vmax}${spec.unit}`;

  document.getElementById("flTitle").textContent = `${spec.label} (${spec.unit})`;
  document.getElementById("flBar").style.background = grad;
  document.getElementById("flMin").textContent = `${spec.vmin}`;
  document.getElementById("flMid").textContent = `${mid}`;
  document.getElementById("flMax").textContent = `${spec.vmax}`;
}

function updateActiveDriveHighlight() {
  document.querySelectorAll("#driveList .drive-item").forEach(el => {
    const i = parseInt(el.dataset.driveIdx, 10);
    el.classList.toggle("active-drive", i === state.activeDriveIdx);
  });
}

function renderDriveList() {
  const container = document.getElementById("driveList");
  container.innerHTML = "";
  PAYLOAD.drives.forEach((d, idx) => {
    const div = document.createElement("div");
    div.className = "drive-item" + (idx === state.activeDriveIdx ? " active-drive" : "");
    div.dataset.driveIdx = String(idx);
    const gpsPct = Math.round((d.nGps / Math.max(1, d.nRows)) * 100);
    div.innerHTML = `
      <div class="drive-top">
        <input type="checkbox" ${state.visible[idx] ? "checked" : ""} data-toggle="${idx}" />
        <span class="swatch" style="background:${d.color};"></span>
        <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${d.fileName}">${d.name}</span>
      </div>
      <div class="drive-meta">${d.distanceKm.toFixed(1)} km · ${(d.durationS/60).toFixed(1)} min · ${d.zones}Z · GPS ${gpsPct}%</div>
      <div class="drive-actions">
        ${PAYLOAD.drives.length > 1 ? `<button class="sm" data-jump="${idx}" title="Jump cursor to start of this file">Jump</button>` : ""}
        ${PAYLOAD.drives.length > 1 ? `<button class="sm" data-solo="${idx}">Solo</button>` : ""}
        <button class="sm" data-fit="${idx}">Fit</button>
      </div>
    `;
    container.appendChild(div);
  });

  container.querySelectorAll("input[data-toggle]").forEach(cb => {
    cb.addEventListener("change", () => {
      const i = parseInt(cb.dataset.toggle, 10);
      state.visible[i] = cb.checked;
      redrawMap();
      if (!state.visible[state.activeDriveIdx]) {
        const firstVis = state.visible.findIndex(Boolean);
        if (firstVis >= 0) {
          selectSample(firstVis, firstValidGpsIndex(PAYLOAD.drives[firstVis]));
          updateActiveDriveHighlight();
          return;
        }
      }
      drawStripChart();
    });
  });
  container.querySelectorAll("button[data-jump]").forEach(btn => {
    btn.addEventListener("click", () => {
      const i = parseInt(btn.dataset.jump, 10);
      const wasHidden = !state.visible[i];
      state.visible[i] = true;
      selectSample(i, firstValidGpsIndex(PAYLOAD.drives[i]));
      if (wasHidden) {
        renderDriveList();
        redrawMap();
      } else {
        updateActiveDriveHighlight();
      }
    });
  });
  container.querySelectorAll("button[data-solo]").forEach(btn => {
    btn.addEventListener("click", () => {
      const i = parseInt(btn.dataset.solo, 10);
      state.visible = state.visible.map((_, k) => k === i);
      selectSample(i, firstValidGpsIndex(PAYLOAD.drives[i]));
      renderDriveList();
      redrawMap();
      fitDriveBounds(i);
    });
  });
  container.querySelectorAll("button[data-fit]").forEach(btn => {
    btn.addEventListener("click", () => fitDriveBounds(parseInt(btn.dataset.fit, 10)));
  });
}

function firstValidGpsIndex(d) {
  for (let i = 0; i < d.nRows; i++) if (d.lat[i] !== null) return i;
  return 0;
}

function fitDriveBounds(idx) {
  const d = PAYLOAD.drives[idx];
  const pts = [];
  for (let i = 0; i < d.nRows; i++) if (d.lat[i] !== null) pts.push([d.lat[i], d.lon[i]]);
  if (pts.length > 0) map.fitBounds(pts, { padding: [36, 36], maxZoom: 16 });
}

function fitVisibleBounds() {
  const pts = [];
  PAYLOAD.drives.forEach((d, idx) => {
    if (!state.visible[idx]) return;
    for (let i = 0; i < d.nRows; i++) if (d.lat[i] !== null) pts.push([d.lat[i], d.lon[i]]);
  });
  if (pts.length > 0) map.fitBounds(pts, { padding: [36, 36], maxZoom: 16 });
}

// --- Map drawing ---
function redrawMap() {
  routeLayerGroup.clearLayers();
  pinLayerGroup.clearLayers();

  const spec = currentMetricSpec();
  const span = Math.max(1e-6, spec.vmax - spec.vmin);
  const multi = PAYLOAD.drives.length > 1;

  PAYLOAD.drives.forEach((d, dIdx) => {
    if (!state.visible[dIdx]) return;
    const coords = shiftedCoords(d, driveOffsetFor(dIdx));
    const vals = d.metrics[spec.key] || [];
    const validIdxs = [];
    for (let i = 0; i < d.nRows; i++) if (coords.lat[i] !== null) validIdxs.push(i);
    if (validIdxs.length === 0) return;

    // 1. Continuous casing stroke (colored by drive when comparing multiple drives)
    let run = [];
    const flushRun = () => {
      if (run.length >= 2) {
        L.polyline(run, {
          color: multi ? d.color : "#10161c",
          weight: multi ? 8.5 : 7.5,
          opacity: 0.85,
          interactive: false,
        }).addTo(routeLayerGroup);
      }
      run = [];
    };

    for (let k = 0; k < validIdxs.length; k++) {
      const i = validIdxs[k];
      if (k > 0) {
        const prev = validIdxs[k - 1];
        const dt = (d.elapsedS[i] ?? 0) - (d.elapsedS[prev] ?? 0);
        const dist = haversineM(d.lat[prev], d.lon[prev], d.lat[i], d.lon[i]);
        if (dt > 20 || dist > 1500) {
          flushRun();
          L.polyline([[coords.lat[prev], coords.lon[prev]], [coords.lat[i], coords.lon[i]]], {
            color: "#78909c", weight: 2.5, dashArray: "6, 6", opacity: 0.7, interactive: false,
          }).addTo(routeLayerGroup);
        }
      }
      run.push([coords.lat[i], coords.lon[i]]);
    }
    flushRun();

    // 2. Colored telemetry segments (clickable to jump inspector & strip chart)
    for (let k = 0; k < validIdxs.length - 1; k++) {
      const a = validIdxs[k], b = validIdxs[k + 1];
      const dt = (d.elapsedS[b] ?? 0) - (d.elapsedS[a] ?? 0);
      const dist = haversineM(d.lat[a], d.lon[a], d.lat[b], d.lon[b]);
      if (dt > 20 || dist > 1500) continue;

      let segColor = d.color;
      if (state.colorMode === "metric") {
        const va = vals[a], vb = vals[b];
        const v = (va !== null && vb !== null) ? 0.5 * (va + vb) : (va !== null ? va : vb);
        segColor = (v !== null && v !== undefined) ? samplePalette(spec.palette, (v - spec.vmin) / span) : "#607d8b";
      }

      const seg = L.polyline([[coords.lat[a], coords.lon[a]], [coords.lat[b], coords.lon[b]]], {
        color: segColor, weight: 4.5, opacity: 0.96,
      });
      seg.on("click", () => {
        selectSample(dIdx, a);
        renderDriveList();
      });
      seg.addTo(routeLayerGroup);
    }

    // 3. Start / End pins
    if (state.showEndpoints) {
      const s0 = validIdxs[0], s1 = validIdxs[validIdxs.length - 1];
      L.circleMarker([coords.lat[s0], coords.lon[s0]], {
        radius: 6, color: "#fff", weight: 2, fillColor: "#2e7d32", fillOpacity: 1
      }).bindTooltip(`Start · ${d.name}`).addTo(pinLayerGroup);
      L.circleMarker([coords.lat[s1], coords.lon[s1]], {
        radius: 6, color: "#fff", weight: 2, fillColor: "#c62828", fillOpacity: 1
      }).bindTooltip(`End · ${d.name}`).addTo(pinLayerGroup);
    }

    // 4. HOT_SWING / COLD_SWING markers
    if (state.showEvents) {
      for (const i of validIdxs) {
        const tag = d.markers[i];
        if (!tag) continue;
        const isHot = tag.toUpperCase().includes("HOT");
        const m = L.circleMarker([coords.lat[i], coords.lon[i]], {
          radius: 7.5, color: "#fff", weight: 2,
          fillColor: isHot ? "#ff5722" : "#0288d1", fillOpacity: 0.95
        });
        const evapV = d.metrics.evap_c?.[i];
        const cabV = d.metrics.cabin_c?.[i];
        const ftV = d.metrics.foot_fl_c?.[i];
        m.bindTooltip(
          `<b>${tag}</b> (${d.name})<br>t=${fmtMin(d.elapsedS[i])} · Evap ${fmtVal(evapV, "°C")} · Cabin ${fmtVal(cabV, "°C")} · Foot L ${fmtVal(ftV, "°C")}`
        );
        m.on("click", () => { selectSample(dIdx, i); renderDriveList(); });
        m.addTo(pinLayerGroup);
      }
    }

    // 5. Evap icing entries (<2.0°C)
    if (state.showIcing) {
      for (const i of d.evapIcing) {
        if (coords.lat[i] === null) continue;
        const m = L.circleMarker([coords.lat[i], coords.lon[i]], {
          radius: 5.5, color: "#fff", weight: 1.5, fillColor: "#d500f9", fillOpacity: 0.9
        });
        m.bindTooltip(`<b>Evap Icing (&lt;2°C)</b> · ${d.name}<br>Evap: ${fmtVal(d.metrics.evap_c?.[i], "°C")} @ ${fmtMin(d.elapsedS[i])}`);
        m.on("click", () => { selectSample(dIdx, i); renderDriveList(); });
        m.addTo(pinLayerGroup);
      }
    }

    // 6. Evap dT/dt glitch spikes
    if (state.showSpikes) {
      for (const i of d.evapSpikes) {
        if (coords.lat[i] === null) continue;
        const m = L.circleMarker([coords.lat[i], coords.lon[i]], {
          radius: 5, color: "#000", weight: 1.5, fillColor: "#ff1744", fillOpacity: 0.95
        });
        m.bindTooltip(`<b>Evap dT/dt Glitch</b> · ${d.name}<br>Evap: ${fmtVal(d.metrics.evap_c?.[i], "°C")} @ ${fmtMin(d.elapsedS[i])}`);
        m.on("click", () => { selectSample(dIdx, i); renderDriveList(); });
        m.addTo(pinLayerGroup);
      }
    }
  });
}

function fmtVal(v, unit = "") {
  return (v === null || v === undefined) ? "--" : `${v}${unit}`;
}

function fmtMin(sec) {
  if (sec === null || sec === undefined) return "--";
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return `${m}:${String(s).padStart(2, "0")}`;
}

function updateCursorOnMap() {
  const d = PAYLOAD.drives[state.activeDriveIdx];
  const i = state.activeSampleIdx;
  if (!d || i === null || i === undefined) return;
  const coords = shiftedCoords(d, driveOffsetFor(state.activeDriveIdx));
  if (coords.lat[i] !== null && coords.lon[i] !== null) {
    cursorMarker.setLatLng([coords.lat[i], coords.lon[i]]);
    if (!cursorAdded) { cursorMarker.addTo(map); cursorAdded = true; }
  } else if (cursorAdded) {
    map.removeLayer(cursorMarker);
    cursorAdded = false;
  }
}

function selectSample(driveIdx, sampleIdx) {
  state.activeDriveIdx = driveIdx;
  state.activeSampleIdx = sampleIdx;
  const d = PAYLOAD.drives[driveIdx];
  const i = sampleIdx;
  updateCursorOnMap();
  updateDatasetReadouts();
  drawStripChart();

  document.getElementById("hudDriveTag").textContent = d.name;
  const ts = d.timestamps[i] ? d.timestamps[i].replace("T", " ").slice(0, 19) : "";
  const mTag = d.markers[i] ? ` · [${d.markers[i]}]` : "";
  document.getElementById("hudTime").textContent = `t=${fmtMin(d.elapsedS[i])} (${ts})${mTag}`;

  const cells = [
    ["Evap", fmtVal(d.metrics.evap_c?.[i], "°C")],
    ["Cabin / Set", `${fmtVal(d.metrics.cabin_c?.[i], "°")} / ${fmtVal(d.extra.target_fl_c?.[i], "°")}`],
    ["Fr Foot L/R", `${fmtVal(d.metrics.foot_fl_c?.[i])} / ${fmtVal(d.metrics.foot_fr_c?.[i], "°C")}`],
    ["Fr Vent L/R", `${fmtVal(d.metrics.vent_fl_c?.[i])} / ${fmtVal(d.metrics.vent_fr_c?.[i], "°C")}`],
    ...(d.zones === 4 ? [
      ["Rr Foot L/R", `${fmtVal(d.metrics.foot_rl_c?.[i])} / ${fmtVal(d.metrics.foot_rr_c?.[i], "°C")}`],
    ] : []),
    ["Glass / Dew", `${fmtVal(d.metrics.windshield_c?.[i], "°")} / ${fmtVal(d.extra.dew_point_c?.[i], "°")}`],
    ["Mix L / Def", `${fmtVal(d.metrics.flap_mix_l_pct?.[i], "%")} / ${fmtVal(d.metrics.flap_defrost_pct?.[i], "%")}`],
    ["PTC / Blower", `${fmtVal(d.metrics.ptc_duty_pct?.[i], "%")} / ${fmtVal(d.metrics.blower_pct_front?.[i], "%")}`],
    ["Outside / Cool", `${fmtVal(d.metrics.outside_c?.[i], "°")} / ${fmtVal(d.metrics.b58_coolant_c?.[i], "°")}`],
    ["Speed / Alt", `${fmtVal(d.metrics.gps_speed_kmh?.[i], " km/h")} · ${fmtVal(d.metrics.gps_alt_m?.[i], "m")}`],
    ["12V / GPS ±", `${fmtVal(d.metrics.battery_v?.[i], "V")} · ±${fmtVal(d.extra.gps_accuracy_m?.[i], "m")}`],
  ];

  const grid = document.getElementById("hudGrid");
  grid.innerHTML = cells.map(([k, v]) => `<div class="hud-cell"><div class="hud-k">${k}</div><div class="hud-v">${v}</div></div>`).join("");
}

// --- Synchronized Multi-Dataset HTML5 Canvas Strip Chart (joins visible drives chronologically) ---
const canvas = document.getElementById("stripCanvas");
const ctx = canvas.getContext("2d");

function buildJoinedTimeline() {
  let driveIndices = [];
  for (let i = 0; i < PAYLOAD.drives.length; i++) {
    if (state.visible[i]) driveIndices.push(i);
  }
  if (driveIndices.length === 0) {
    driveIndices = PAYLOAD.drives.map((_, i) => i);
  }

  const segments = [];
  const boundaries = [];
  let tCursor = 0;
  let prevLastTs = null;

  for (let sIdx = 0; sIdx < driveIndices.length; sIdx++) {
    const driveIdx = driveIndices[sIdx];
    const d = PAYLOAD.drives[driveIdx];
    const el = d.elapsedS;
    let t0 = Infinity;
    for (let i = 0; i < d.nRows; i++) {
      if (el[i] !== null && el[i] !== undefined && el[i] < t0) t0 = el[i];
    }
    if (!isFinite(t0)) t0 = 0;

    if (sIdx > 0) {
      let gapS = 15.0;
      let gapNote = "";
      if (prevLastTs !== null && d.firstTsS !== null) {
        const realGap = d.firstTsS - prevLastTs;
        if (realGap >= 0 && realGap <= 600) {
          gapS = Math.max(2.0, realGap);
        } else if (realGap > 600) {
          gapS = 15.0;
          const mins = realGap / 60.0;
          gapNote = mins >= 90 ? ` (+${(mins / 60.0).toFixed(1)}h)` : ` (+${Math.round(mins)}m)`;
        }
      }
      tCursor += gapS;
      boundaries.push({
        t: tCursor,
        label: `${d.shortLabel}${gapNote}`,
        driveIdx,
        color: d.color,
      });
    }

    const joinedT = new Array(d.nRows);
    let segMax = tCursor;
    for (let i = 0; i < d.nRows; i++) {
      const v = el[i];
      if (v === null || v === undefined) {
        joinedT[i] = null;
      } else {
        const jt = (v - t0) + tCursor;
        joinedT[i] = jt;
        if (jt > segMax) segMax = jt;
      }
    }

    segments.push({
      driveIdx,
      drive: d,
      tStart: tCursor,
      tEnd: segMax,
      joinedT,
    });
    tCursor = segMax;
    prevLastTs = d.lastTsS;
  }

  return {
    segments,
    boundaries,
    tMin: 0,
    tMax: Math.max(1, tCursor),
  };
}

function computeUnitRange(segments, keys, unit) {
  if (unit === "0/1") return [-0.1, 1.1];
  const vals = [];
  for (const seg of segments) {
    for (const k of keys) {
      const arr = seg.drive.metrics[k] || [];
      for (const v of arr) if (v !== null && v !== undefined) vals.push(v);
    }
  }
  let lo = vals.length ? Math.min(...vals) : 0;
  let hi = vals.length ? Math.max(...vals) : 10;
  if (hi - lo < 1) { lo -= 1; hi += 1; }
  const pad = (hi - lo) * 0.08;
  return [lo - pad, hi + pad];
}

function drawStripChart() {
  const timeline = buildJoinedTimeline();
  state.lastTimeline = timeline;
  if (!timeline.segments.length) return;

  const activeDrive = PAYLOAD.drives[state.activeDriveIdx] || timeline.segments[0].drive;
  const multiSeg = timeline.segments.length > 1;

  const rect = canvas.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  const w = Math.max(100, Math.floor(rect.width));
  const h = Math.max(50, Math.floor(rect.height));
  if (canvas.width !== w * dpr || canvas.height !== h * dpr) {
    canvas.width = w * dpr;
    canvas.height = h * dpr;
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  // Group active graph datasets by unit; the Map Color Metric's unit owns the Left Y-axis,
  // a second distinct unit (if any) owns the Right Y-axis, and any 3rd+ unit auto-scales cleanly.
  const primarySpec = currentMetricSpec();
  const leftUnit = primarySpec.unit;
  const unitOrder = [leftUnit];
  const keysByUnit = { [leftUnit]: [] };
  for (const k of state.graphMetrics) {
    const u = metricSpecByKey(k).unit;
    if (!keysByUnit[u]) {
      keysByUnit[u] = [];
      unitOrder.push(u);
    }
    keysByUnit[u].push(k);
  }
  const rightUnit = unitOrder.length > 1 ? unitOrder[1] : null;

  const padL = 48;
  const padR = rightUnit ? 48 : 16;
  const padT = multiSeg ? 22 : 14;
  const padB = 20;
  const pw = w - padL - padR;
  const ph = h - padT - padB;
  if (pw <= 10 || ph <= 10) return;

  const tMin = timeline.tMin;
  const tMax = timeline.tMax;
  const xOf = (t) => padL + ((t - tMin) / (tMax - tMin)) * pw;

  const rangesByUnit = {};
  for (const u of unitOrder) {
    rangesByUnit[u] = computeUnitRange(timeline.segments, keysByUnit[u], u);
  }
  const yOfUnit = (u, v) => {
    const [lo, hi] = rangesByUnit[u];
    return padT + ph * (1 - (v - lo) / (hi - lo));
  };

  // Horizontal grid + Left Y-axis ticks
  const [lMin, lMax] = rangesByUnit[leftUnit];
  const nGrid = Math.max(2, Math.min(5, Math.floor(ph / 36)));
  ctx.strokeStyle = "#222d38";
  ctx.lineWidth = 1;
  ctx.font = "10px monospace";
  ctx.fillStyle = "#90a4ae";
  for (let g = 0; g <= nGrid; g++) {
    const gy = padT + (ph * g) / nGrid;
    ctx.beginPath(); ctx.moveTo(padL, gy); ctx.lineTo(w - padR, gy); ctx.stroke();
    const lv = lMax - ((lMax - lMin) * g) / nGrid;
    ctx.textAlign = "right";
    ctx.fillText(lv.toFixed(1), padL - 5, gy + 3);
  }
  ctx.fillStyle = getSeriesColor(state.metricKey);
  ctx.textAlign = "right";
  ctx.fillText(leftUnit, padL - 5, Math.min(11, padT - 4));

  // Right Y-axis ticks (if a 2nd unit is active)
  if (rightUnit) {
    const [rMin, rMax] = rangesByUnit[rightUnit];
    const rightColor = getSeriesColor(keysByUnit[rightUnit][0]);
    ctx.fillStyle = rightColor;
    ctx.textAlign = "left";
    ctx.fillText(rightUnit, w - padR + 5, Math.min(11, padT - 4));
    for (let g = 0; g <= nGrid; g++) {
      const gy = padT + (ph * g) / nGrid;
      const rv = rMax - ((rMax - rMin) * g) / nGrid;
      ctx.fillText(rv.toFixed(1), w - padR + 5, gy + 3);
    }
  }

  // Time axis ticks
  const nTicks = Math.max(3, Math.min(12, Math.floor(pw / 90)));
  ctx.fillStyle = "#7f94a8";
  ctx.textAlign = "center";
  for (let k = 0; k <= nTicks; k++) {
    const tv = tMin + ((tMax - tMin) * k) / nTicks;
    ctx.fillText(fmtMin(tv), xOf(tv), h - 5);
  }

  // Icing band if Evap is plotted on the left °C axis
  if (state.graphMetrics.includes("evap_c") && leftUnit === "°C" && lMin < 2.0 && lMax > -1.0) {
    const top = Math.max(padT, yOfUnit(leftUnit, 2.0));
    const bot = Math.min(padT + ph, yOfUnit(leftUnit, -1.0));
    if (bot > top) {
      ctx.fillStyle = "rgba(255, 23, 68, 0.14)";
      ctx.fillRect(padL, top, pw, bot - top);
    }
  }

  // Multi-file segment header strips & vertical file-join separation lines (like plot_ihka_log.py)
  if (multiSeg) {
    for (const seg of timeline.segments) {
      const sx0 = xOf(seg.tStart);
      const sx1 = xOf(seg.tEnd);
      ctx.fillStyle = seg.drive.color;
      ctx.globalAlpha = seg.driveIdx === state.activeDriveIdx ? 0.9 : 0.45;
      ctx.fillRect(sx0, padT - 4, Math.max(2, sx1 - sx0), 3);
    }
    ctx.globalAlpha = 1.0;

    for (const b of timeline.boundaries) {
      const bx = xOf(b.t);
      ctx.strokeStyle = "#78909c";
      ctx.lineWidth = 1.2;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(bx, padT - 4);
      ctx.lineTo(bx, padT + ph);
      ctx.stroke();
    }
    ctx.setLineDash([]);
  }

  // Plot all active datasets across all joined segments (never bridging across file boundaries)
  const orderedKeys = [
    ...state.graphMetrics.filter(k => k !== state.metricKey),
    state.metricKey,
  ];
  for (const k of orderedKeys) {
    const spec = metricSpecByKey(k);
    const clr = getSeriesColor(k);
    const isMap = k === state.metricKey;
    ctx.strokeStyle = clr;
    ctx.lineWidth = isMap ? 2.4 : 1.5;
    ctx.beginPath();
    for (const seg of timeline.segments) {
      const arr = seg.drive.metrics[k] || [];
      let pen = false;
      for (let i = 0; i < seg.drive.nRows; i++) {
        const v = arr[i], t = seg.joinedT[i];
        if (v === null || v === undefined || t === null) { pen = false; continue; }
        const x = xOf(t), y = yOfUnit(spec.unit, v);
        if (!pen) { ctx.moveTo(x, y); pen = true; } else ctx.lineTo(x, y);
      }
    }
    ctx.stroke();
  }

  // HOT_SWING / COLD_SWING vertical markers across all joined segments
  for (const seg of timeline.segments) {
    const d = seg.drive;
    for (let i = 0; i < d.nRows; i++) {
      const tag = d.markers[i];
      if (!tag || seg.joinedT[i] === null) continue;
      const x = xOf(seg.joinedT[i]);
      ctx.strokeStyle = tag.toUpperCase().includes("HOT") ? "#ff5722" : "#0288d1";
      ctx.lineWidth = 1.6;
      ctx.setLineDash([4, 3]);
      ctx.beginPath(); ctx.moveTo(x, padT); ctx.lineTo(x, padT + ph); ctx.stroke();
      ctx.setLineDash([]);
    }
  }

  // Draw subtle file-start / boundary labels along the top strip (on top of curves for readability)
  if (multiSeg) {
    ctx.font = "10px monospace";
    ctx.textAlign = "left";
    const labels = [
      { x: padL + 2, text: timeline.segments[0].drive.shortLabel, color: timeline.segments[0].drive.color },
      ...timeline.boundaries.map(b => ({ x: xOf(b.t) + 3, text: b.label, color: b.color })),
    ];
    let lastLabelRight = -Infinity;
    for (const item of labels) {
      const tw = ctx.measureText(item.text).width;
      const boxW = tw + 10;
      let lx = item.x;
      if (lx + boxW > w - padR - 2) lx = Math.max(padL + 2, w - padR - boxW - 2);
      if (lx < lastLabelRight + 3) continue;
      ctx.fillStyle = "rgba(15, 20, 25, 0.86)";
      ctx.fillRect(lx, 2, boxW, 13);
      ctx.fillStyle = item.color;
      ctx.fillRect(lx, 2, 2.5, 13);
      ctx.fillStyle = "#cfd8dc";
      ctx.fillText(item.text, lx + 5, 12);
      lastLabelRight = lx + boxW;
    }
  }

  // Active vertical scrub cursor + dots on every active dataset
  const activeSeg = timeline.segments.find(s => s.driveIdx === state.activeDriveIdx);
  if (activeSeg && state.activeSampleIdx !== null && activeSeg.joinedT[state.activeSampleIdx] !== null) {
    const cx = xOf(activeSeg.joinedT[state.activeSampleIdx]);
    ctx.strokeStyle = "#ffeb3b";
    ctx.lineWidth = 1.4;
    ctx.beginPath(); ctx.moveTo(cx, padT); ctx.lineTo(cx, padT + ph); ctx.stroke();
    for (const k of orderedKeys) {
      const spec = metricSpecByKey(k);
      const pv = activeSeg.drive.metrics[k]?.[state.activeSampleIdx];
      if (pv !== null && pv !== undefined) {
        const isMap = k === state.metricKey;
        ctx.fillStyle = getSeriesColor(k);
        ctx.strokeStyle = "#0e1318";
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        ctx.arc(cx, yOfUnit(spec.unit, pv), isMap ? 4.5 : 3.2, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
      }
    }
  }

  // Header drive name + interactive legend chips (click any chip to set Map Color Metric)
  const titleEl = document.getElementById("chartDriveName");
  if (multiSeg) {
    titleEl.innerHTML = `${timeline.segments.length} files joined · <span style="display:inline-block;width:8px;height:8px;border-radius:2px;background:${activeDrive.color};vertical-align:middle;margin-right:4px;"></span>${_escapeHtml(activeDrive.name)}`;
  } else {
    titleEl.textContent = `${activeDrive.name} (${activeDrive.fileName})`;
  }

  const legendEl = document.getElementById("chartLegend");
  legendEl.innerHTML = "";
  for (const k of state.graphMetrics) {
    const spec = metricSpecByKey(k);
    const clr = getSeriesColor(k);
    const isMap = k === state.metricKey;
    const curVal = state.activeSampleIdx !== null ? activeDrive.metrics[k]?.[state.activeSampleIdx] : null;
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "legend-chip" + (isMap ? " is-map" : "");
    chip.title = isMap ? "Active Map Color Metric" : "Click to color map by this dataset";
    chip.innerHTML = `
      <span class="legend-dot" style="background:${clr};"></span>
      <span>${spec.label}</span>
      <span class="legend-val">${fmtVal(curVal, spec.unit)}</span>
      ${isMap ? '<span class="map-pill active">MAP</span>' : ""}
    `;
    chip.addEventListener("click", () => setMapColorMetric(k));
    legendEl.appendChild(chip);
  }
}

function scrubFromCanvasEvent(ev) {
  const timeline = state.lastTimeline || buildJoinedTimeline();
  if (!timeline.segments.length) return;
  const rect = canvas.getBoundingClientRect();
  const unitSet = new Set(state.graphMetrics.map(k => metricSpecByKey(k).unit));
  const padL = 48;
  const padR = unitSet.size > 1 ? 48 : 16;
  const pw = rect.width - padL - padR;
  if (pw <= 10) return;
  const frac = Math.max(0, Math.min(1, (ev.clientX - rect.left - padL) / pw));
  const targetT = timeline.tMin + frac * (timeline.tMax - timeline.tMin);

  // Pick the segment containing targetT (or nearest endpoint if in a file gap)
  let bestSeg = timeline.segments[0];
  let bestDist = Infinity;
  for (const seg of timeline.segments) {
    if (targetT >= seg.tStart && targetT <= seg.tEnd) {
      bestSeg = seg;
      bestDist = 0;
      break;
    }
    const dist = targetT < seg.tStart ? (seg.tStart - targetT) : (targetT - seg.tEnd);
    if (dist < bestDist) {
      bestDist = dist;
      bestSeg = seg;
    }
  }

  const tArr = bestSeg.joinedT;
  const n = bestSeg.drive.nRows;
  if (n === 0) return;
  let lo = 0, hi = n - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if ((tArr[mid] ?? bestSeg.tStart) < targetT) lo = mid + 1; else hi = mid;
  }
  if (lo > 0 && Math.abs((tArr[lo - 1] ?? bestSeg.tStart) - targetT) < Math.abs((tArr[lo] ?? bestSeg.tStart) - targetT)) {
    lo -= 1;
  }

  const prevDriveIdx = state.activeDriveIdx;
  selectSample(bestSeg.driveIdx, lo);
  if (bestSeg.driveIdx !== prevDriveIdx) {
    updateActiveDriveHighlight();
  }
}

canvas.addEventListener("mousemove", scrubFromCanvasEvent);
canvas.addEventListener("click", scrubFromCanvasEvent);
window.addEventListener("resize", () => {
  map.invalidateSize({ animate: false });
  drawStripChart();
});

initUi();
</script>
</body>
</html>
"""


def render_interactive_html(
    drives: Sequence[DriveData],
    default_metric: str,
    html_path: Path,
    serve_command: str = "",
) -> str:
    payload = build_html_payload(drives, default_metric, serve_command=serve_command)
    safe_json = json.dumps(payload, separators=(",", ":"), allow_nan=False).replace("</", "<\\/")
    html = HTML_TEMPLATE.replace("__PAYLOAD_JSON__", safe_json)
    html_path.parent.mkdir(parents=True, exist_ok=True)
    html_path.write_text(html, encoding="utf-8")
    print(f"[+] Saved interactive HTML map -> {html_path}")
    return html


def serve_interactive_html(html_text: str, html_name: str, open_browser: bool = True) -> None:
    """Serve the interactive map over http://127.0.0.1 with an OSM-policy-compliant cached tile proxy."""
    served_html = html_text.replace(
        "const LOCAL_OSM_PROXY = null;",
        'const LOCAL_OSM_PROXY = "/tiles/osm/{z}/{x}/{y}.png";',
        1,
    ).encode("utf-8")
    cache_dir = get_tile_cache_dir()
    osm_template = BASEMAP_URLS["osm"][0]
    tile_re = re.compile(r"^/tiles/osm/(\d{1,2})/(\d+)/(\d+)\.png$")

    class MapHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/", f"/{html_name}"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(served_html)))
                self.end_headers()
                self.wfile.write(served_html)
                return

            m = tile_re.match(path)
            if m:
                z, x, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
                max_xy = 1 << z
                if 0 <= z <= 19 and 0 <= x < max_xy and 0 <= y < max_xy:
                    data = fetch_tile_bytes(osm_template, z, x, y, cache_dir)
                    if data is not None:
                        self.send_response(200)
                        self.send_header("Content-Type", "image/png")
                        self.send_header("Cache-Control", f"public, max-age={MIN_TILE_CACHE_S}")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                        return
                    self.send_error(502, "Upstream OSM tile fetch failed")
                    return

            self.send_error(404)

        def log_message(self, format: str, *args) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MapHandler)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    print(f"[+] Serving map with OSM-compliant local tile cache -> {url}", flush=True)
    print("    Press Ctrl+C to stop the local server.", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[+] Local map server stopped.")
    finally:
        server.server_close()


# ---------------------------------------------------------------------------
# Main CLI entry point
# ---------------------------------------------------------------------------

def pick_csv_files_dialog(title: str) -> Optional[List[Path]]:
    """Open a native multi-file dialog for IHKA CSV logs.
    Returns selected Paths (empty if cancelled), or None if no GUI toolkit is available.
    """
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception:
        return None

    try:
        root = tk.Tk()
    except Exception:
        return None

    root.withdraw()
    try:
        root.attributes("-topmost", True)
    except Exception:
        pass
    try:
        selected = filedialog.askopenfilenames(
            parent=root,
            title=title,
            filetypes=[
                ("IHKA CSV logs", "*.csv"),
                ("All files", "*.*"),
            ],
        )
    finally:
        try:
            root.destroy()
        except Exception:
            pass
    return [Path(p) for p in selected if p]


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="Plot one or more BMW G30/G31 IHKA_G11 GPS CSV logs onto an interactive HTML map and/or static PNG."
    )
    parser.add_argument(
        "csv_files",
        nargs="*",
        help="One or more IHKA CSV logs containing gps_lat/gps_lon columns (if omitted, opens a file selection dialog).",
    )
    parser.add_argument(
        "--metric",
        default="cabin_c",
        choices=list(METRIC_BY_KEY.keys()),
        help="Initial metric for HTML and rendered metric for static PNG (default: cabin_c).",
    )
    parser.add_argument(
        "--list-metrics",
        action="store_true",
        help="Print all available metric keys and exit.",
    )
    parser.add_argument(
        "--html",
        help="Output path for standalone interactive HTML map (default: <first_csv>_map.html).",
    )
    parser.add_argument(
        "--no-html",
        action="store_true",
        help="Skip generating the interactive HTML file (useful when only exporting --png).",
    )
    parser.add_argument(
        "--png",
        help="Optional output path for static high-res PNG map (e.g. drive_evap_map.png).",
    )
    parser.add_argument(
        "--basemap",
        default="osm",
        choices=["osm", "none"],
        help="Tile basemap style for static PNG export (default: osm).",
    )
    parser.add_argument(
        "--offset-m",
        type=float,
        default=0.0,
        help="Lateral lane offset in meters between overlaid drives in static PNG (default: 0).",
    )
    parser.add_argument(
        "--max-accuracy",
        type=float,
        default=60.0,
        help="Ignore GPS points with accuracy worse than this many meters; 0 disables filtering (default: 60).",
    )
    parser.add_argument(
        "--spike-rate",
        type=float,
        default=2.5,
        help="Evaporator dT/dt spike alert threshold in °C/s (default: 2.5).",
    )
    parser.add_argument(
        "--dpi",
        type=int,
        default=200,
        help="DPI for static PNG export (default: 200).",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="Serve the interactive HTML map locally with OSM-compliant tile caching and open it in your browser.",
    )
    parser.add_argument(
        "--serve",
        action="store_true",
        help="Serve the interactive HTML map on localhost with OSM-compliant tile caching (without auto-opening).",
    )
    args = parser.parse_args()

    if args.list_metrics:
        print("Available --metric keys:")
        for m in METRIC_SPECS:
            rear = " [4-zone]" if m.rear_only else ""
            print(f"  {m.key:<20s}  {m.label} ({m.unit}){rear}")
        return

    picked_via_dialog = False
    if args.csv_files:
        csv_paths = [Path(p) for p in args.csv_files]
    else:
        picked = pick_csv_files_dialog("Select IHKA GPS CSV Log File(s)")
        if picked is None:
            parser.error("at least one CSV logfile is required")
        if not picked:
            print("[*] No CSV files selected.", file=sys.stderr)
            return
        csv_paths = picked
        picked_via_dialog = True

    for p in csv_paths:
        if not p.exists():
            print(f"[!] File not found: {p}", file=sys.stderr)
            sys.exit(1)

    drives: List[DriveData] = []
    for p in csv_paths:
        d = load_drive(p, len(drives), max_accuracy_m=args.max_accuracy, spike_rate=args.spike_rate)
        if d is not None:
            drives.append(d)

    if not drives:
        print(
            "[!] None of the input CSV files contained valid GPS fixes.\n"
            "    Record a drive with v1.1.0+ and Location permission granted, then re-run.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Sort multiple drives chronologically if timestamps are present (matching plot_ihka_log.py)
    if len(drives) > 1 and all(d.first_ts_epoch_s is not None for d in drives):
        drives.sort(key=lambda d: (d.first_ts_epoch_s, d.index))
        for new_idx, d in enumerate(drives):
            d.index = new_idx
            d.color = DRIVE_COLORS[new_idx % len(DRIVE_COLORS)]

    print(f"\n=== Loaded {len(drives)} GPS Drive(s) ===")
    for d in drives:
        print(
            f"  #{d.index + 1} {d.name} ({d.file_name}): "
            f"{d.distance_km:.2f} km, {d.duration_s / 60.0:.1f} min, "
            f"{d.n_gps}/{d.n_rows} GPS fixes, {d.zones}-zone"
        )

    html_text: Optional[str] = None
    html_path: Optional[Path] = None
    if not args.no_html:
        if args.html:
            html_path = Path(args.html)
        else:
            suffix = f"_plus{len(drives) - 1}_map.html" if len(drives) > 1 else "_map.html"
            html_path = csv_paths[0].with_name(csv_paths[0].stem + suffix)
        raw_arg_strs = args.csv_files if not picked_via_dialog else [str(p) for p in csv_paths]
        quoted_args = [f'"{a}"' if any(ch in a for ch in " \t") else a for a in raw_arg_strs]
        if getattr(sys, "frozen", False):
            exe_ref = Path(sys.executable).name
            if any(ch in exe_ref for ch in " \t"):
                exe_ref = f'"{exe_ref}"'
            serve_cmd = f"{exe_ref} {' '.join(quoted_args)} --open"
        else:
            script_ref = sys.argv[0] or "plot_ihka_map.py"
            if any(ch in script_ref for ch in " \t"):
                script_ref = f'"{script_ref}"'
            serve_cmd = f"python {script_ref} {' '.join(quoted_args)} --open"
        html_text = render_interactive_html(drives, args.metric, html_path, serve_command=serve_cmd)

    if args.png:
        render_static_png(
            drives,
            metric_key=args.metric,
            png_path=Path(args.png),
            basemap=args.basemap,
            offset_m=args.offset_m,
            dpi=args.dpi,
        )

    if html_text is not None and html_path is not None:
        if args.open or args.serve:
            serve_interactive_html(html_text, html_path.name, open_browser=args.open)
        elif picked_via_dialog:
            webbrowser.open(html_path.resolve().as_uri())


if __name__ == "__main__":
    main()

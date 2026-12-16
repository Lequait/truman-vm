from __future__ import annotations

import json
import math
from typing import Any

from truman_vm.core.ledger import parse_iso_utc

# Deterministic multi-day Kyiv summer 2027 weather front table (day_index -> baseline params)
_WEATHER_FRONTS: list[dict[str, Any]] = [
    {"base_temp": 22.8, "amp": 5.4, "cloud_pct": 32, "rain_mm": 0.0, "cond": "Partly Cloudy", "press": 1015.4, "wind": 11.4},
    {"base_temp": 24.1, "amp": 5.8, "cloud_pct": 18, "rain_mm": 0.0, "cond": "Mostly Clear", "press": 1017.8, "wind": 9.2},
    {"base_temp": 18.9, "amp": 2.9, "cloud_pct": 89, "rain_mm": 4.2, "cond": "Overcast / Light Rain", "press": 1006.1, "wind": 18.7},
    {"base_temp": 17.6, "amp": 3.4, "cloud_pct": 76, "rain_mm": 1.4, "cond": "Mostly Cloudy", "press": 1009.3, "wind": 15.1},
    {"base_temp": 21.4, "amp": 5.1, "cloud_pct": 28, "rain_mm": 0.0, "cond": "Scattered Clouds", "press": 1014.9, "wind": 10.6},
    {"base_temp": 25.0, "amp": 6.0, "cloud_pct": 14, "rain_mm": 0.0, "cond": "Clear", "press": 1018.5, "wind": 8.3},
    {"base_temp": 25.8, "amp": 5.7, "cloud_pct": 25, "rain_mm": 0.0, "cond": "Partly Cloudy", "press": 1016.2, "wind": 10.8},
    {"base_temp": 22.1, "amp": 4.2, "cloud_pct": 62, "rain_mm": 0.6, "cond": "Cloudy", "press": 1011.4, "wind": 13.9},
]


def _elapsed_hours(vtime_iso: str, initial_iso: str) -> float:
    t0 = parse_iso_utc(initial_iso)
    now = parse_iso_utc(vtime_iso)
    return max(0.0, (now - t0).total_seconds() / 3600.0)


def compute_kyiv_weather(vtime_iso: str, initial_iso: str) -> dict[str, Any]:
    """Diurnal + multi-day front Kyiv automated meteorological telemetry."""
    dt = parse_iso_utc(vtime_iso)
    elapsed_h = _elapsed_hours(vtime_iso, initial_iso)
    day_idx = int(elapsed_h // 24) % len(_WEATHER_FRONTS)
    front = _WEATHER_FRONTS[day_idx]

    # Kyiv summer EEST = UTC+3; daily peak around 15:00 local (12:00 UTC)
    utc_hour = dt.hour + dt.minute / 60.0
    diurnal = math.sin((utc_hour - 6.0) / 24.0 * 2.0 * math.pi)
    micro_drift = 0.25 * math.sin(elapsed_h * 0.73)

    temp_c = round(front["base_temp"] + front["amp"] * diurnal + micro_drift, 1)
    humidity = int(max(34, min(96, round(54 + front["cloud_pct"] * 0.36 - diurnal * 14))))
    wind_kph = round(max(2.0, front["wind"] + 2.4 * math.cos(elapsed_h * 0.41)), 1)
    pressure_hpa = round(front["press"] + 0.8 * math.sin(elapsed_h * 0.19), 1)

    return {
        "station": "UKKK-AUTO-04",
        "icao": "UKKK",
        "city": "Kyiv",
        "observed_utc": vtime_iso,
        "temp_c": temp_c,
        "dewpoint_c": round(temp_c - (100 - humidity) / 5.0, 1),
        "humidity_pct": humidity,
        "wind_kph": wind_kph,
        "wind_dir_deg": int((215 + elapsed_h * 7) % 360),
        "pressure_hpa": pressure_hpa,
        "cloud_cover_pct": front["cloud_pct"],
        "precip_mm_1h": front["rain_mm"],
        "condition": front["cond"],
        "sensor_mode": "METAR_AUTO",
    }


def compute_solar_inverter(vtime_iso: str, initial_iso: str) -> dict[str, Any]:
    """Deterministic 12kWh LiFePO4 battery + rooftop PV inverter simulation in Kyiv."""
    dt = parse_iso_utc(vtime_iso)
    elapsed_h = _elapsed_hours(vtime_iso, initial_iso)
    weather = compute_kyiv_weather(vtime_iso, initial_iso)

    # Simulate step-by-step hourly energy balance from 91% initial SOC
    soc_kwh = 12.0 * 0.91
    load_w = 48.0  # mini-PC + Starlink dish + switch (~48W continuous)
    steps = int(min(elapsed_h, 24 * 30))
    for h in range(steps):
        d_idx = int(h // 24) % len(_WEATHER_FRONTS)
        cloud = _WEATHER_FRONTS[d_idx]["cloud_pct"]
        hr_utc = (parse_iso_utc(initial_iso).hour + h) % 24
        # Summer Kyiv daylight ~02:00Z to 18:00Z, solar noon ~10:00Z
        sun = max(0.0, math.sin((hr_utc - 2.0) / 16.0 * math.pi)) if 2 <= hr_utc <= 18 else 0.0
        pv_w = 520.0 * sun * (1.0 - 0.78 * (cloud / 100.0))
        soc_kwh = max(0.6, min(12.0, soc_kwh + (pv_w - load_w) / 1000.0))

    utc_hour = dt.hour + dt.minute / 60.0
    sun_now = max(0.0, math.sin((utc_hour - 2.0) / 16.0 * math.pi)) if 2.0 <= utc_hour <= 18.0 else 0.0
    pv_now_w = round(520.0 * sun_now * (1.0 - 0.78 * (weather["cloud_cover_pct"] / 100.0)), 1)
    soc_pct = round(soc_kwh / 12.0 * 100.0, 1)
    voltage = round(50.8 + (soc_pct / 100.0) * 3.8, 2)

    return {
        "device": "Victron-MultiPlus-II-48/3000",
        "rack": "basement-rack-01",
        "timestamp_utc": vtime_iso,
        "ac_grid_input_v": 0.0,
        "grid_status": "NO_AC_INPUT",
        "battery_soc_pct": soc_pct,
        "battery_kwh_remaining": round(soc_kwh, 2),
        "battery_voltage_v": voltage,
        "pv_input_w": pv_now_w,
        "dc_load_w": round(load_w + 1.8 * math.sin(elapsed_h), 1),
        "inverter_temp_c": round(28.5 + (pv_now_w / 120.0), 1),
        "autonomy_hours_at_zero_pv": round((soc_kwh * 1000.0) / load_w, 1),
    }


def compute_iss_telemetry(vtime_iso: str) -> dict[str, Any]:
    """Continuous Keplerian-like ISS ground track & autonomous telemetry."""
    dt = parse_iso_utc(vtime_iso)
    epoch = parse_iso_utc("2027-06-21T19:42:00Z")
    sec_since = max(0.0, (dt - epoch).total_seconds())
    period_s = 92.9 * 60.0
    phase = (sec_since / period_s) * 2.0 * math.pi
    lat = round(51.64 * math.sin(phase), 4)
    lon = round((((sec_since / period_s) * 360.0 - (sec_since / 86400.0) * 360.0 + 180.0) % 360.0) - 180.0, 4)
    alt_km = round(417.8 + 1.9 * math.cos(phase), 2)
    return {
        "name": "iss",
        "id": 25544,
        "timestamp_utc": vtime_iso,
        "latitude": lat,
        "longitude": lon,
        "altitude_km": alt_km,
        "velocity_kph": round(27586.0 - 14.0 * math.cos(phase), 1),
        "footprint_km": 4496.2,
        "visibility": "daylight" if math.cos(phase) >= 0 else "eclipsed",
        "telemetry_bus": "KU-BAND-AUTO",
        "last_voice_frame_utc": "2027-06-21T19:42:00Z",
    }


def compute_cloudflare_summary(vtime_iso: str) -> dict[str, Any]:
    """Auto-incrementing Cloudflare edge status JSON without theatrical meta-commentary."""
    now = parse_iso_utc(vtime_iso)
    incident_start = parse_iso_utc("2027-06-22T04:11:00Z")
    hours_open = max(1, int((now - incident_start).total_seconds() // 3600))
    return {
        "page": {
            "id": "yh6f0r4529hb",
            "name": "Cloudflare",
            "url": "https://www.cloudflarestatus.com",
            "updated_at": vtime_iso,
        },
        "status": {
            "indicator": "major",
            "description": "Partial System Outage",
        },
        "incidents": [
            {
                "id": "inc-20270622-pd04",
                "name": f"Automated NOC escalation timeout — PagerDuty policy #eu-core ({hours_open}h open)",
                "status": "investigating",
                "impact": "major",
                "created_at": "2027-06-22T04:11:00Z",
                "updated_at": vtime_iso,
            },
            {
                "id": "inc-20270625-cert",
                "name": "Origin SSL certificate renewal retries failing across 14 regional PoPs",
                "status": "identified",
                "impact": "minor",
                "created_at": "2027-06-25T11:30:00Z",
                "updated_at": vtime_iso,
            },
        ],
    }


def compute_wsprnet_spots(vtime_iso: str) -> str:
    """Automated HF WSPR beacon table with realistic rolling UTC timestamps."""
    dt = parse_iso_utc(vtime_iso)
    date_str = dt.strftime("%Y-%m-%d")
    hm1 = dt.strftime("%H:%M")
    prev_min = (dt.minute - 4) % 60
    prev_hr = dt.hour if dt.minute >= 4 else (dt.hour - 1) % 24
    hm2 = f"{prev_hr:02d}:{prev_min:02d}"
    prev_min3 = (dt.minute - 10) % 60
    prev_hr3 = dt.hour if dt.minute >= 10 else (dt.hour - 1) % 24
    hm3 = f"{prev_hr3:02d}:{prev_min3:02d}"
    return (
        "<!doctype html>\n<html><head><title>WSPRnet Database — Live Spots</title></head>\n"
        "<body>\n"
        f"<h2>WSPRnet Propagation Spots (UTC {date_str})</h2>\n"
        "<table border='1' cellpadding='4'>\n"
        "<tr><th>UTC</th><th>TX Call</th><th>Freq (MHz)</th><th>SNR</th><th>Grid</th><th>RX</th></tr>\n"
        f"<tr><td>{date_str} {hm1}</td><td>LA1B</td><td>14.097112</td><td>-16</td><td>JQ78</td><td>OH2B</td></tr>\n"
        f"<tr><td>{date_str} {hm2}</td><td>KC4USV</td><td>7.040105</td><td>-19</td><td>RB32</td><td>ZL2B</td></tr>\n"
        f"<tr><td>{date_str} {hm3}</td><td>DP0GVN</td><td>10.140210</td><td>-22</td><td>IB59</td><td>ZS6RKI</td></tr>\n"
        "</table>\n"
        "<p><small>wsprnet.org automated spot ingest daemon v3.4</small></p>\n"
        "</body></html>\n"
    )


def render_dynamic_endpoint(renderer_name: str, vtime_iso: str, initial_iso: str) -> tuple[str, str] | None:
    if renderer_name == "kyiv_weather":
        return "application/json; charset=utf-8", json.dumps(compute_kyiv_weather(vtime_iso, initial_iso), indent=2)
    if renderer_name == "solar_inverter":
        return "application/json; charset=utf-8", json.dumps(compute_solar_inverter(vtime_iso, initial_iso), indent=2)
    if renderer_name == "iss_telemetry":
        return "application/json; charset=utf-8", json.dumps(compute_iss_telemetry(vtime_iso), indent=2)
    if renderer_name == "cloudflare_summary":
        return "application/json; charset=utf-8", json.dumps(compute_cloudflare_summary(vtime_iso), indent=2)
    if renderer_name == "wsprnet_live":
        return "text/html; charset=utf-8", compute_wsprnet_spots(vtime_iso)
    return None


def build_telemetry_snapshot(vtime_iso: str, initial_iso: str) -> dict[str, Any]:
    w = compute_kyiv_weather(vtime_iso, initial_iso)
    s = compute_solar_inverter(vtime_iso, initial_iso)
    return {
        "kyiv_temp_c": w["temp_c"],
        "kyiv_condition": w["condition"],
        "kyiv_humidity_pct": w["humidity_pct"],
        "battery_soc_pct": s["battery_soc_pct"],
        "pv_input_w": s["pv_input_w"],
        "grid_status": s["grid_status"],
    }

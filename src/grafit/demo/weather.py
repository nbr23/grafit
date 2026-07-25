"""Offline weather for the demo dataset.

`weather_hourly` is normally filled at import time from the Open-Meteo archive, which the
demo can't rely on: it needs network, it rate limits, and the demo's dates move with
`--end-date`. This models Los Angeles climate normals instead, with per-day seeded noise
so a given day always gets the same weather.
"""

import math
import random
from datetime import datetime, timedelta, timezone

from grafit import weather
from grafit.demo.localtime import utc_offset

# Los Angeles (KLAX) monthly mean temperatures, degrees C, January first.
_MONTHLY_MEAN_C = (15.0, 15.4, 16.3, 17.8, 19.4, 21.4, 23.6, 24.1, 23.2, 21.0, 17.9, 15.4)
_MONTHLY_HUMIDITY_PCT = (58, 62, 66, 68, 73, 76, 74, 73, 70, 66, 60, 57)
_DIURNAL_AMPLITUDE_C = 6.4
_DIURNAL_HUMIDITY_PCT = 14.0


def _day_rng(day):
    return random.Random(f"grafit-demo-weather:{day.isoformat()}")


def _diurnal(local_hour):
    """-1 at the 04:00 minimum, +1 at the 16:00 maximum."""
    return -math.cos(2 * math.pi * (local_hour - 4.0) / 24.0)


def _day_offsets(day):
    rng = _day_rng(day)
    return rng.gauss(0.0, 2.4), rng.gauss(0.0, 5.0)


def temperature_c(when, tz_offset_seconds):
    """Modelled temperature at a UTC datetime, for the given local UTC offset."""
    local = when + timedelta(seconds=tz_offset_seconds)
    temp_offset, _ = _day_offsets(local.date())
    mean = _MONTHLY_MEAN_C[local.month - 1]
    local_hour = local.hour + local.minute / 60.0
    return mean + _DIURNAL_AMPLITUDE_C * _diurnal(local_hour) + temp_offset


def hourly_rows(date, tz_offset_seconds):
    """24 hourly readings for a UTC date, shaped like weather.fetch_hourly()."""
    midnight = datetime(date.year, date.month, date.day, tzinfo=timezone.utc)
    _, humidity_offset = _day_offsets(date)
    rows = []
    for hour in range(24):
        when = midnight + timedelta(hours=hour)
        local = when + timedelta(seconds=tz_offset_seconds)
        local_hour = local.hour + local.minute / 60.0
        temperature = temperature_c(when, tz_offset_seconds)
        humidity = (
            _MONTHLY_HUMIDITY_PCT[local.month - 1]
            - _DIURNAL_HUMIDITY_PCT * _diurnal(local_hour)
            + humidity_offset
        )
        humidity = min(max(humidity, 18.0), 98.0)
        rows.append(
            {
                "hour_timestamp": int(when.timestamp()),
                "temperature_c": round(temperature, 1),
                "apparent_temperature_c": round(
                    temperature + (humidity - 60.0) / 40.0 * 1.4 - 0.6, 1
                ),
                "relativehumidity_pct": round(humidity, 1),
            }
        )
    return rows


def fill(db, *, force=False):
    sessions = weather.sessions_missing_weather(db, force=force)
    if not sessions:
        print("No sessions need weather data.")
        return 0

    filled = 0
    for row in sessions:
        file_hash = row["file_hash"]
        if force:
            db.conn.execute("DELETE FROM weather_hourly WHERE file_hash = ?", (file_hash,))
        start = datetime.fromtimestamp(row["ts"], tz=timezone.utc)
        rows = [
            {"file_hash": file_hash, **reading}
            for reading in hourly_rows(start.date(), utc_offset(start))
        ]
        with db.transaction():
            db.insert_rows("weather_hourly", rows)
        filled += 1

    print(f"Filled synthetic weather for {filled} session(s).")
    return filled

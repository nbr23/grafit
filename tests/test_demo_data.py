"""Generates a short span, imports it, and asserts every table and view the dashboards
read comes back populated and plausible."""

import json
from datetime import UTC, date, datetime, time, timedelta
from importlib import resources
from itertools import pairwise
from pathlib import Path

import pytest
from fitparse import FitFile

from grafit import plane_spotting
from grafit.demo import weather as demo_weather
from grafit.demo.generate import ROTATED_ACTIVITIES, generate
from grafit.demo.localtime import utc_offset
from grafit.importer import import_directory
from tests.conftest import DEMO_DAYS, DEMO_END, DEMO_SEED

# Los Angeles, generously bounded.
LA_BOUNDS = (33.7, 34.4, -118.7, -118.0)
SEMICIRCLES_PER_DEGREE = 2**31 / 180

TABLES = [
    "record",
    "session",
    "lap",
    "activity",
    "event",
    "time_in_zone",
    "monitoring",
    "monitoring_info",
    "monitoring_hr_data",
    "stress_level",
    "respiration_rate",
    "spo2_data",
    "sleep_level",
    "sleep_assessment",
    "hrv_status_summary",
    "hrv_value",
    "skin_temp_overnight",
    "skin_temp_sample",
    "location",
    "plane_sighting",
    "max_met_data",
    "sleep_disruption_severity_period",
    "sleep_disruption_overnight_severity",
    "split_summary",
    "wrist_temperature",
    "weekly_running_load",
    "running_tolerance",
]

VIEWS = [
    "record_v",
    "session_v",
    "lap_v",
    "daily_steps_v",
    "daily_stress_v",
    "daily_resting_hr_v",
    "daily_body_battery_v",
    "body_battery_v",
    "sleep_assessment_v",
    "sleep_stage_totals_v",
    "nap_event_v",
    "local_day_v",
    "plane_sighting_v",
    "wrist_temperature_v",
    "weekly_running_load_v",
    "daily_running_load_v",
]


def count(db, table):
    return db.conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]


@pytest.mark.parametrize("table", TABLES)
def test_table_is_populated(demo_db, table):
    assert count(demo_db, table) > 0


@pytest.mark.parametrize("view", VIEWS)
def test_view_is_populated(demo_db, view):
    assert count(demo_db, view) > 0


def test_file_tree_mirrors_a_garmin_dump(demo_tree):
    directories = {path.name for path in demo_tree.iterdir()}
    assert directories == {
        "Activity",
        "Monitor",
        "Sleep",
        "HRVStatus",
        "SkinTemp",
        "Location",
        "Metrics",
        "SlpDisr",
        "SUMMARY",
    }
    assert len(list((demo_tree / "Monitor").glob("*.fit"))) == DEMO_DAYS
    assert (demo_tree / "Location" / "Lctns.fit").exists()


def test_generation_is_deterministic(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    for dest in (first, second):
        generate(dest, days=3, end_date=DEMO_END, seed=DEMO_SEED)

    written = sorted(path.relative_to(first) for path in first.rglob("*.[fF][iI][tT]"))
    assert written == sorted(path.relative_to(second) for path in second.rglob("*.[fF][iI][tT]"))
    for relative in written:
        assert (first / relative).read_bytes() == (second / relative).read_bytes()


def test_sessions_have_plausible_summaries(demo_db):
    rows = demo_db.conn.execute("""
        SELECT sport, total_distance, total_elapsed_time, avg_heart_rate, max_heart_rate,
               total_calories, enhanced_avg_speed, start_position_lat, start_position_long,
               local_start_time, tz_offset_seconds
        FROM session_v WHERE sport != 'generic'
        """).fetchall()
    assert len(rows) >= DEMO_DAYS // 2

    min_lat, max_lat, min_lon, max_lon = LA_BOUNDS
    for row in rows:
        assert row["sport"] in ("running", "walking", "cycling", "hiking")
        assert 1000 < row["total_distance"] < 60000
        assert 600 < row["total_elapsed_time"] < 4 * 3600
        assert 60 < row["avg_heart_rate"] < row["max_heart_rate"] < 200
        assert row["total_calories"] > 50
        assert 0.5 < row["enhanced_avg_speed"] < 15
        assert min_lat < row["start_position_lat"] / SEMICIRCLES_PER_DEGREE < max_lat
        assert min_lon < row["start_position_long"] / SEMICIRCLES_PER_DEGREE < max_lon
        assert row["tz_offset_seconds"] in (-8 * 3600, -7 * 3600)


def test_records_stay_in_los_angeles(demo_db):
    min_lat, max_lat, min_lon, max_lon = LA_BOUNDS
    row = demo_db.conn.execute(
        """
        SELECT MIN(position_lat) / ? AS min_lat, MAX(position_lat) / ? AS max_lat,
               MIN(position_long) / ? AS min_lon, MAX(position_long) / ? AS max_lon,
               MIN(heart_rate) AS min_hr, MAX(heart_rate) AS max_hr,
               MAX(enhanced_speed) AS max_speed, MAX(distance) AS max_distance
        FROM record
        """,
        (SEMICIRCLES_PER_DEGREE,) * 4,
    ).fetchone()
    assert min_lat < row["min_lat"] and row["max_lat"] < max_lat
    assert min_lon < row["min_lon"] and row["max_lon"] < max_lon
    assert 50 < row["min_hr"] and row["max_hr"] < 200
    assert row["max_speed"] < 16
    assert row["max_distance"] > 3000


def test_daily_wellness_is_plausible(demo_db):
    steps = demo_db.conn.execute(
        "SELECT total_steps FROM daily_steps_v WHERE device = '*'"
    ).fetchall()
    assert len(steps) >= DEMO_DAYS - 1
    assert all(2000 < row["total_steps"] < 40000 for row in steps)

    battery = demo_db.conn.execute(
        "SELECT * FROM daily_body_battery_v WHERE device = '*'"
    ).fetchall()
    assert all(0 < row["min_body_battery"] < row["max_body_battery"] <= 100 for row in battery)

    sleep = demo_db.conn.execute(
        "SELECT sleep_hours, overall_sleep_score, awakenings_count FROM sleep_assessment_v"
        " WHERE device = '*'"
    ).fetchall()
    assert len(sleep) == DEMO_DAYS
    assert all(5 < row["sleep_hours"] < 10 for row in sleep)
    assert all(20 <= row["overall_sleep_score"] <= 99 for row in sleep)

    stages = demo_db.conn.execute(
        "SELECT * FROM sleep_stage_totals_v WHERE device = '*'"
    ).fetchall()
    assert all(20 < row["deep_minutes"] < 150 for row in stages)
    assert all(row["light_minutes"] > row["deep_minutes"] for row in stages)
    assert all(30 < row["rem_minutes"] < 180 for row in stages)


def _has_raw_field(message, name):
    return any(fd.field_def is not None and fd.field_def.name == name for fd in message.fields)


def test_monitor_files_use_the_device_encodings(demo_tree):
    path = sorted((demo_tree / "Monitor").glob("*.fit"))[DEMO_DAYS // 2]
    monitoring = list(FitFile(str(path)).get_messages("monitoring"))
    heart_rate = [m for m in monitoring if m.get_value("heart_rate") is not None]
    counters = [
        m
        for m in monitoring
        if _has_raw_field(m, "cycles") and not _has_raw_field(m, "activity_type")
    ]
    assert heart_rate and counters
    for message in heart_rate + counters:
        assert message.get_value("timestamp") is None
        assert message.get_value("timestamp_16") is not None
    for message in counters:
        assert _has_raw_field(message, "current_activity_type_intensity")


def test_monitoring_is_fully_timestamped(demo_db):
    row = demo_db.conn.execute(
        "SELECT COUNT(*) AS n, COUNT(timestamp) AS timed, COUNT(timestamp_16) AS ts16 "
        "FROM monitoring"
    ).fetchone()
    assert row["timed"] == row["n"]
    assert row["ts16"] > 0

    per_day = demo_db.conn.execute(
        "SELECT COUNT(heart_rate) AS samples FROM monitoring GROUP BY date(timestamp, 'unixepoch')"
    ).fetchall()
    assert [row["samples"] for row in per_day] == [24 * 60] * DEMO_DAYS


def test_every_night_has_overnight_heart_rate(demo_db):
    nights = demo_db.conn.execute("""
        SELECT COUNT(m.heart_rate) AS samples, MIN(m.heart_rate) AS low, MAX(m.heart_rate) AS high
        FROM sleep_assessment_v sa
        LEFT JOIN monitoring m
          ON m.heart_rate IS NOT NULL AND m.timestamp BETWEEN sa.sleep_start AND sa.sleep_end
        WHERE sa.device = '*'
        GROUP BY sa.id
        """).fetchall()
    assert len(nights) == DEMO_DAYS
    for night in nights:
        assert night["samples"] > 4 * 60
        assert 35 < night["low"] and night["high"] < 90


def test_every_night_has_skin_temperature_samples(demo_db):
    nights = demo_db.conn.execute("""
        SELECT COUNT(st.deviation) AS samples, AVG(st.deviation) AS mean
        FROM sleep_assessment_v sa
        LEFT JOIN skin_temp_sample st ON st.timestamp BETWEEN sa.sleep_start AND sa.sleep_end
        WHERE sa.device = '*'
        GROUP BY sa.id
        """).fetchall()
    assert len(nights) == DEMO_DAYS
    for night in nights:
        assert night["samples"] > 4 * 60
        assert -3 < night["mean"] < 1


def test_every_day_has_a_wrist_temperature_series(demo_db):
    days = demo_db.conn.execute(
        """
        SELECT d.day, (d.end_ts - d.start_ts) / 1800 AS slots, COUNT(w.time) AS written,
          AVG(w.celsius) AS mean
        FROM local_day_v d
        LEFT JOIN wrist_temperature_v w ON w.time >= d.start_ts AND w.time < d.end_ts
        WHERE d.day BETWEEN ? AND ?
        GROUP BY d.day
        ORDER BY d.day
        """,
        ((DEMO_END - timedelta(days=DEMO_DAYS - 1)).isoformat(), DEMO_END.isoformat()),
    ).fetchall()
    assert len(days) == DEMO_DAYS
    *complete, last = days
    assert all(day["written"] == day["slots"] for day in complete)
    assert last["written"] > 24
    assert all(30 < day["mean"] < 33 for day in days)


def test_wrist_temperature_is_plausible(demo_db):
    low, high = demo_db.conn.execute(
        "SELECT MIN(celsius), MAX(celsius) FROM wrist_temperature_v"
    ).fetchone()
    assert 25 < low and high < 36
    nights = demo_db.conn.execute("""
        SELECT AVG(w.celsius) AS mean
        FROM sleep_assessment_v sa
        JOIN wrist_temperature_v w
          ON w.time >= sa.sleep_start + 3600 AND w.time + 1800 <= sa.sleep_end
        WHERE sa.device = '*'
        GROUP BY sa.id
        """).fetchall()
    assert len(nights) == DEMO_DAYS
    assert all(33 < night["mean"] < 35.5 for night in nights)
    runs = demo_db.conn.execute("""
        SELECT AVG(w.celsius) AS mean
        FROM session s
        JOIN wrist_temperature_v w
          ON w.time >= s.start_time AND w.time + 1800 <= s.start_time + s.total_elapsed_time
        WHERE s.sport = 'running'
        GROUP BY s.id
        """).fetchall()
    assert runs
    assert all(27 < run["mean"] < 30 for run in runs)


def test_overlapping_wrist_temperature_writes_keep_the_newest(demo_db):
    rows = demo_db.conn.execute("""
        WITH written AS (
          SELECT wt.start_time + 1800 * je.key AS time, wt.timestamp AS written_at,
            je.value AS celsius
          FROM wrist_temperature wt, json_each(wt.temperature) je
          WHERE je.value IS NOT NULL
        )
        SELECT v.celsius,
          (SELECT COUNT(*) FROM written w WHERE w.time = v.time) AS writes,
          (SELECT w.celsius FROM written w WHERE w.time = v.time
           ORDER BY w.written_at DESC LIMIT 1) AS newest,
          (SELECT w.celsius FROM written w WHERE w.time = v.time
           ORDER BY w.written_at LIMIT 1) AS oldest
        FROM wrist_temperature_v v
        """).fetchall()
    times = demo_db.conn.execute("SELECT COUNT(DISTINCT time) FROM wrist_temperature_v").fetchone()
    assert len(rows) == times[0]
    rewritten = [row for row in rows if row["writes"] > 1]
    assert len(rewritten) >= 2 * 3 * (DEMO_DAYS - 1)
    assert all(row["celsius"] == row["newest"] for row in rewritten)
    assert any(row["oldest"] != row["newest"] for row in rewritten)


def test_vo2_max_updates_after_every_run(demo_db):
    rows = demo_db.conn.execute("""
        SELECT m.vo2_max, m.update_time - (s.start_time + s.total_elapsed_time) AS delay
        FROM session_v s
        LEFT JOIN max_met_data m
          ON m.update_time BETWEEN s.start_time AND s.start_time + s.total_elapsed_time + 60
        WHERE s.sport = 'running' AND NOT s.summary_only
        ORDER BY s.start_time
        """).fetchall()
    assert len(rows) == count(demo_db, "max_met_data")
    persona = resources.files("grafit.demo") / "data" / "persona.json"
    low, high = json.loads(persona.read_text(encoding="utf-8"))["physiology"]["vo2_max_range"]
    values = [row["vo2_max"] for row in rows]
    assert all(low <= value <= high for value in values)
    assert values == sorted(values)
    assert {row["delay"] for row in rows} == {10}


def test_impact_load_is_on_every_run_and_nothing_else(demo_db):
    rows = demo_db.conn.execute(
        "SELECT sport, impact_load, total_distance FROM session_v ORDER BY start_time"
    ).fetchall()
    runs = [row for row in rows if row["sport"] == "running"]
    assert runs
    assert all(row["impact_load"] is not None for row in runs)
    assert all(row["impact_load"] is None for row in rows if row["sport"] != "running")
    for row in runs:
        assert 1.0 <= row["impact_load"] / row["total_distance"] < 1.8


def _runs(db):
    return db.conn.execute("""
        SELECT local_day, start_time + total_elapsed_time AS end_time, impact_load,
          CAST(total_distance AS INTEGER) AS distance, summary_only
        FROM session_v
        WHERE sport = 'running'
        """).fetchall()


def test_running_load_writes_sum_the_runs_before_them(demo_db):
    writes = demo_db.conn.execute("""
        SELECT w.timestamp, w.week, w.impact_load, w.distance, w.running_tolerance,
          rt.seven_day_distance, rt.running_tolerance AS rated, d.day
        FROM weekly_running_load w
        JOIN running_tolerance rt ON rt.import_id = w.import_id
        JOIN local_day_v d ON w.timestamp >= d.start_ts AND w.timestamp < d.end_ts
        """).fetchall()
    assert len(writes) == count(demo_db, "weekly_running_load")
    runs = _runs(demo_db)
    assert runs
    for write in writes:
        day = date.fromisoformat(write["day"])
        monday = date(1990, 1, 1) + timedelta(weeks=write["week"])
        assert monday.weekday() == 0
        assert monday <= day < monday + timedelta(days=7)
        done = [run for run in runs if run["end_time"] <= write["timestamp"]]
        week = [run for run in done if monday.isoformat() <= run["local_day"] <= write["day"]]
        first = (day - timedelta(days=6)).isoformat()
        seven_days = [run for run in done if first <= run["local_day"] <= write["day"]]
        assert write["impact_load"] == sum(run["impact_load"] for run in week)
        assert write["distance"] == sum(run["distance"] for run in week)
        assert write["seven_day_distance"] == sum(run["distance"] for run in seven_days)
        assert write["rated"] == write["running_tolerance"]


def test_running_load_is_written_several_times_a_day(demo_db):
    days = demo_db.conn.execute(
        """
        SELECT d.day, MIN(w.timestamp) - d.start_ts AS first_s, COUNT(w.id) AS writes,
          COUNT(DISTINCT w.running_tolerance) AS tolerances
        FROM local_day_v d
        LEFT JOIN weekly_running_load w ON w.timestamp >= d.start_ts AND w.timestamp < d.end_ts
        WHERE d.day BETWEEN ? AND ?
        GROUP BY d.day
        """,
        ((DEMO_END - timedelta(days=DEMO_DAYS - 1)).isoformat(), DEMO_END.isoformat()),
    ).fetchall()
    assert len(days) == DEMO_DAYS
    assert all(0 < day["first_s"] < 300 for day in days)
    assert all(day["tolerances"] == 1 for day in days)
    assert max(day["writes"] for day in days) >= 3
    after_runs = demo_db.conn.execute("""
        SELECT COUNT(w.id)
        FROM session_v s
        JOIN weekly_running_load w
          ON w.timestamp BETWEEN s.start_time + s.total_elapsed_time
            AND s.start_time + s.total_elapsed_time + 60
        WHERE s.sport = 'running'
        """).fetchone()[0]
    assert after_runs == sum(not run["summary_only"] for run in _runs(demo_db))


def test_running_tolerance_moves_slowly(demo_db):
    tolerances = [
        row[0]
        for row in demo_db.conn.execute(
            "SELECT running_tolerance FROM daily_running_load_v WHERE device = '*' ORDER BY day"
        )
    ]
    assert len(tolerances) == DEMO_DAYS
    steps = [abs(b - a) / a for a, b in pairwise(tolerances)]
    assert any(steps)
    assert max(steps) < 0.02


def test_running_load_views_keep_each_periods_last_write(demo_db):
    days = demo_db.conn.execute("""
        SELECT d.day, d.week_start, d.impact_load, d.distance_km, d.running_tolerance
        FROM daily_running_load_v d
        WHERE d.device = '*'
          AND d.day = (
            SELECT MAX(x.day) FROM daily_running_load_v x
            WHERE x.device = '*' AND x.week_start = d.week_start
          )
        ORDER BY d.week_start
        """).fetchall()
    weeks = demo_db.conn.execute("""
        SELECT week_start, impact_load, distance_km, running_tolerance
        FROM weekly_running_load_v
        WHERE device = '*'
        ORDER BY week_start
        """).fetchall()
    assert [tuple(row)[1:] for row in days] == [tuple(row) for row in weeks]
    assert len(weeks) >= DEMO_DAYS // 7
    assert all(date.fromisoformat(row["week_start"]).weekday() == 0 for row in weeks)


def test_every_night_has_a_sleep_disruption_record(demo_db):
    nights = demo_db.conn.execute("""
        SELECT sa.sleep_start, sa.sleep_end, o.import_id, o.severity
        FROM sleep_assessment_v sa
        LEFT JOIN sleep_disruption_overnight_severity o ON o.timestamp = sa.sleep_end
        WHERE sa.device = '*'
        """).fetchall()
    assert len(nights) == DEMO_DAYS
    for night in nights:
        assert night["severity"] in {"none", "low", "medium", "high"}
        periods = demo_db.conn.execute(
            "SELECT timestamp, severity FROM sleep_disruption_severity_period"
            " WHERE import_id = ? ORDER BY message_index",
            (night["import_id"],),
        ).fetchall()
        assert periods[0]["timestamp"] == night["sleep_start"]
        assert periods[0]["severity"] is None
        assert periods[-1]["timestamp"] == night["sleep_end"]
        assert {p["severity"] for p in periods[1:]} <= {"none", "low", "medium", "high"}
        assert [p["timestamp"] for p in periods] == sorted({p["timestamp"] for p in periods})


def test_run_walk_splits_add_up_to_the_run(demo_db):
    runs = demo_db.conn.execute("""
        SELECT s.import_id, s.total_timer_time, s.total_distance
        FROM session s WHERE s.sport = 'running'
        """).fetchall()
    assert runs
    for run in runs:
        splits = {
            row["split_type"]: row
            for row in demo_db.conn.execute(
                "SELECT * FROM split_summary WHERE import_id = ?", (run["import_id"],)
            )
        }
        assert (
            {"interval_active", "rwd_run"}
            <= set(splits)
            <= {
                "interval_active",
                "rwd_run",
                "rwd_walk",
                "rwd_stand",
            }
        )
        active = splits.pop("interval_active")
        assert active["total_timer_time"] == pytest.approx(run["total_timer_time"])
        assert active["total_distance"] == pytest.approx(run["total_distance"], abs=0.05)
        assert sum(row["total_timer_time"] for row in splits.values()) == pytest.approx(
            active["total_timer_time"]
        )
        assert sum(row["total_distance"] for row in splits.values()) == pytest.approx(
            active["total_distance"], abs=0.05
        )


def test_activity_records_carry_the_patched_fields(demo_db):
    records = demo_db.conn.execute("""
        SELECT r.*, r.timestamp - s.start_time AS elapsed
        FROM record r JOIN session s ON s.import_id = r.import_id
        WHERE r.heart_rate IS NOT NULL
        """).fetchall()
    assert records
    for record in records:
        assert record["wrist_heart_rate"] == record["heart_rate"]
        assert 0 < record["body_battery"] <= 100
        assert 0 <= record["stamina"] <= record["stamina_potential"] <= 100
        assert (record["performance_condition"] is None) == (record["elapsed"] < 6 * 60)


def _local_time(timestamp):
    when = datetime.fromtimestamp(timestamp, UTC)
    return (when + timedelta(seconds=utc_offset(when))).time()


def test_step_counters_reset_at_local_midnight(demo_db):
    rows = demo_db.conn.execute("""
        SELECT timestamp, steps, current_activity_type_intensity IS NULL AS is_total
        FROM monitoring
        WHERE activity_type = 'walking' AND steps IS NOT NULL
        ORDER BY timestamp, id
        """).fetchall()
    totals = [index for index, row in enumerate(rows) if row["is_total"]]
    assert len(totals) == DEMO_DAYS
    for index in totals:
        before, total, after = rows[index - 1], rows[index], rows[index + 1]
        assert _local_time(total["timestamp"]) == time(0)
        assert before["steps"] == total["steps"] > after["steps"]


def _local_date(timestamp):
    when = datetime.fromtimestamp(timestamp, UTC)
    return (when + timedelta(seconds=utc_offset(when))).date().isoformat()


def test_daily_steps_follow_the_local_day(demo_db):
    totals = demo_db.conn.execute("""
        SELECT timestamp, SUM(steps) AS steps FROM monitoring
        WHERE current_activity_type_intensity IS NULL AND steps IS NOT NULL
        GROUP BY timestamp
        """).fetchall()
    daily = {
        row["day"]: row["total_steps"]
        for row in demo_db.conn.execute(
            "SELECT day, total_steps FROM daily_steps_v WHERE device = '*'"
        )
    }
    assert len(totals) == DEMO_DAYS
    for total in totals:
        assert daily[_local_date(total["timestamp"] - 1)] == total["steps"]


def test_sleep_and_sessions_fall_on_the_local_day(demo_db):
    nights = [
        row["local_day"]
        for row in demo_db.conn.execute(
            "SELECT local_day FROM sleep_assessment_v WHERE device = '*' ORDER BY 1"
        )
    ]
    first = DEMO_END - timedelta(days=DEMO_DAYS - 1)
    assert nights == [(first + timedelta(days=n)).isoformat() for n in range(DEMO_DAYS)]

    sessions = demo_db.conn.execute("""
        SELECT s.local_day, il.file_path FROM session_v s
        JOIN _import_log il ON il.id = s.import_id
        WHERE NOT s.summary_only
        """).fetchall()
    assert sessions
    for session in sessions:
        assert Path(session["file_path"]).stem[:10] == session["local_day"]


def test_every_activity_has_a_summary_and_the_oldest_only_that(demo_tree, demo_db):
    activities = list((demo_tree / "Activity").glob("*.fit"))
    summaries = list((demo_tree / "SUMMARY").glob("*.FIT"))
    assert len(summaries) == len(activities) + ROTATED_ACTIVITIES

    sessions = demo_db.conn.execute("""
        SELECT s.local_day, s.summary_only, il.file_id FROM session_v s
        JOIN _import_log il ON il.id = s.import_id
        """).fetchall()
    assert len(sessions) == len(activities) + ROTATED_ACTIVITIES
    assert count(demo_db, "session") == len(sessions) + len(activities)
    summary_only = [row for row in sessions if row["summary_only"]]
    assert len(summary_only) == ROTATED_ACTIVITIES
    assert all(row["file_id"].startswith("SUMMARY_") for row in summary_only)
    first = (DEMO_END - timedelta(days=DEMO_DAYS - 1)).isoformat()
    assert all(row["local_day"] < first for row in summary_only)
    assert all(row["local_day"] >= first for row in sessions if not row["summary_only"])

    summary_laps = demo_db.conn.execute("""
        SELECT COUNT(*) FROM lap_v l
        JOIN device_v d ON d.import_id = l.import_id
        WHERE d.file_type = 'activity_summary'
        """).fetchone()[0]
    rotated_laps = demo_db.conn.execute(
        "SELECT SUM(num_laps) FROM session_v WHERE summary_only"
    ).fetchone()[0]
    assert summary_laps == rotated_laps


def test_time_in_zone_matches_the_dashboard_shape(demo_db):
    rows = demo_db.conn.execute(
        "SELECT reference_mesg, time_in_hr_zone, hr_zone_high_boundary FROM time_in_zone"
    ).fetchall()
    assert rows
    for row in rows:
        assert row["reference_mesg"] == "session"
        zones = json.loads(row["time_in_hr_zone"])
        assert len(zones) == 7
        assert sum(zones) > 0
        assert len(json.loads(row["hr_zone_high_boundary"])) == 6


def test_plane_sightings_decode_through_the_dev_field_path(demo_db):
    rows = demo_db.conn.execute(
        "SELECT * FROM plane_sighting_v WHERE lap_trigger IS NOT 'session_end'"
    ).fetchall()
    assert len(rows) >= 2
    assert all(row["lap_trigger"] == "manual" for row in rows)

    outings = demo_db.conn.execute(
        "SELECT COUNT(DISTINCT import_id) FROM plane_sighting"
    ).fetchone()[0]
    auto_close = demo_db.conn.execute(
        "SELECT COUNT(*) FROM plane_sighting_v WHERE lap_trigger = 'session_end'"
    ).fetchone()[0]
    assert auto_close == outings

    for row in rows:
        assert row["callsign"] and row["icao24"] and row["registration"]
        assert row["emitter_category"] is not None
        assert row["altitude_m"] > 0
        assert row["speed_ms"] > 0
        assert row["squawk"].isdigit()
        if row["route"]:
            assert row["arr"] == "LAX" or row["dep"] == "LAX"
        assert row["aircraft_lat"] != 0.0 and row["user_lat"] != 0.0
        assert row["distance_km"] is None or row["distance_km"] > 0


def test_every_dataset_gets_exactly_one_concorde(demo_db):
    rows = demo_db.conn.execute("""
        SELECT * FROM plane_sighting_v
        WHERE aircraft_type = 'CONC' AND lap_trigger IS NOT 'session_end'
        """).fetchall()
    assert len(rows) == 1
    assert rows[0]["operator"] == "Air France"
    assert rows[0]["registration"] == "F-BVFB"
    assert rows[0]["altitude_m"] > 0


def test_the_concorde_shows_up_even_with_no_spotting_session(db, tmp_path):
    dest = tmp_path / "tiny"
    generate(dest, days=2, end_date=DEMO_END, seed=DEMO_SEED)
    import_directory(db, dest)
    assert (
        db.conn.execute(
            "SELECT COUNT(*) FROM plane_sighting WHERE lap_trigger IS NOT 'session_end'"
        ).fetchone()[0]
        >= 1
    )
    assert (
        db.conn.execute(
            "SELECT COUNT(DISTINCT registration) FROM plane_sighting WHERE registration = 'F-BVFB'"
        ).fetchone()[0]
        == 1
    )


def test_only_the_spotting_activity_is_detected_as_plane_spotting(demo_tree):
    activities = sorted((demo_tree / "Activity").glob("*.fit"))
    detected = [path for path in activities if plane_spotting.is_plane_spotting_file(path)]
    assert detected, "no plane-spotting activity was generated in the test window"
    assert len(detected) < len(activities)


def test_saved_locations_carry_their_name(demo_db):
    rows = demo_db.conn.execute("SELECT name, message_index FROM location ORDER BY id").fetchall()
    assert rows
    assert all(":" in row["name"] for row in rows)
    assert [row["message_index"] for row in rows] == list(range(len(rows)))
    overflow = demo_db.conn.execute(
        "SELECT COUNT(*) FROM location WHERE _extra IS NOT NULL"
    ).fetchone()[0]
    assert overflow == 0


def test_synthetic_weather_fills_every_session(demo_db):
    assert demo_weather.fill(demo_db) > 0
    assert demo_weather.fill(demo_db) == 0  # nothing left to fill

    rows = demo_db.conn.execute(
        "SELECT weather_temperature_c, weather_relativehumidity_pct FROM session_v"
    ).fetchall()
    assert rows
    assert all(0 < row["weather_temperature_c"] < 45 for row in rows)
    assert all(10 < row["weather_relativehumidity_pct"] < 100 for row in rows)


def test_weather_model_follows_the_seasons():
    winter = demo_weather.temperature_c(datetime(2026, 1, 15, 22, tzinfo=UTC), -8 * 3600)
    summer = demo_weather.temperature_c(datetime(2026, 7, 15, 23, tzinfo=UTC), -7 * 3600)
    night = demo_weather.temperature_c(datetime(2026, 7, 15, 12, tzinfo=UTC), -7 * 3600)
    assert winter < summer
    assert night < summer

    rows = demo_weather.hourly_rows(date(2026, 7, 15), -7 * 3600)
    assert len(rows) == 24
    assert rows[0]["hour_timestamp"] + 23 * 3600 == rows[-1]["hour_timestamp"]

import sqlite3

import pytest
from fitparse.profile import MESSAGE_TYPES

from grafit.schema import (
    _collect_columns,
    generate_full_schema,
    generate_table_ddl,
    get_table_columns,
    message_table_column_specs,
    schema_fingerprint,
)


def test_generate_full_schema_is_valid_sql(tmp_path):
    schema = generate_full_schema()
    db_path = tmp_path / "schema_test.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(schema)
    tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    table_names = {t[0] for t in tables}
    assert "_import_log" in table_names
    assert "_schema_meta" in table_names
    assert "_field_overflow" in table_names
    assert "record" in table_names
    assert "session" in table_names
    assert "lap" in table_names
    conn.close()


def test_record_table_has_expected_columns():
    cols = get_table_columns("record")
    assert cols is not None
    assert "file_hash" in cols
    assert "timestamp" in cols
    assert "position_lat" in cols
    assert "position_long" in cols
    assert "heart_rate" in cols
    assert "enhanced_speed" in cols
    assert "enhanced_altitude" in cols


def test_record_column_types():
    mt = MESSAGE_TYPES[20]
    columns = dict(_collect_columns(mt))
    assert columns["position_lat"] == "INTEGER"
    assert columns["position_long"] == "INTEGER"
    assert columns["heart_rate"] == "INTEGER"
    assert columns["distance"] == "REAL"
    assert columns["speed"] == "REAL"
    assert columns["enhanced_speed"] == "REAL"
    assert columns["enhanced_altitude"] == "REAL"


def test_message_table_column_specs_includes_body_battery():
    specs = message_table_column_specs()
    assert "stress_level" in specs
    cols = dict(specs["stress_level"])
    assert "body_battery" in cols
    assert "stress_level_time" in cols
    assert "id" not in cols
    assert "file_hash" not in cols


def test_schema_fingerprint_deterministic():
    assert schema_fingerprint() == schema_fingerprint()


def test_schema_fingerprint_changes_with_specs(monkeypatch):
    baseline = schema_fingerprint()
    real = message_table_column_specs()
    drifted = dict(real)
    drifted["stress_level"] = drifted["stress_level"] + [("new_field", "INTEGER")]
    monkeypatch.setattr("grafit.schema.message_table_column_specs", lambda: drifted)
    assert schema_fingerprint() != baseline


def test_session_table_has_sport_index():
    mt = MESSAGE_TYPES[18]
    ddl = generate_table_ddl("session", mt)
    assert "idx_session_sport" in ddl


def test_file_hash_indexes(db):
    names = {
        row["name"] for row in db.conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
    }
    for mt in MESSAGE_TYPES.values():
        has_timestamp = any(f.name.lower() == "timestamp" for f in mt.fields.values())
        assert (f"idx_{mt.name}_file_hash" in names) == (not has_timestamp)
        if has_timestamp:
            assert f"idx_{mt.name}_timestamp" in names
            assert f"idx_{mt.name}_file_hash_timestamp" in names

    assert "idx__field_overflow_file_hash" in names
    assert "idx_plane_sighting_file_hash" not in names
    assert "idx_plane_sighting_timestamp" in names
    assert "idx_plane_sighting_file_hash_timestamp" in names
    assert "idx_weather_hourly_file_hash" not in names
    assert "idx_weather_hourly_hour" in names


@pytest.mark.parametrize(
    "table, index",
    [
        ("record", "idx_record_file_hash_timestamp"),
        ("plane_sighting", "idx_plane_sighting_file_hash_timestamp"),
        ("weather_hourly", "sqlite_autoindex_weather_hourly_1"),
    ],
)
def test_file_hash_lookup_uses_composite_index(db, table, index):
    plan = db.conn.execute(
        f'EXPLAIN QUERY PLAN SELECT * FROM "{table}" WHERE file_hash = ?', ("abc",)
    ).fetchall()
    assert any(f"USING INDEX {index} (file_hash=?)" in row["detail"] for row in plan)


def test_weather_hourly_unique_constraint(db):
    db.insert_rows("weather_hourly", [{"file_hash": "abc", "hour_timestamp": 3600}])
    with pytest.raises(sqlite3.IntegrityError):
        db.insert_rows("weather_hourly", [{"file_hash": "abc", "hour_timestamp": 3600}])


def test_no_duplicate_id_column():
    schema = generate_full_schema()
    for line in schema.split("\n"):
        if line.strip().startswith("id ") and "PRIMARY KEY" not in line:
            assert False, f"Duplicate id column found: {line}"


def test_views_created(tmp_path):
    schema = generate_full_schema()
    db_path = tmp_path / "view_test.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(schema)
    views = conn.execute("SELECT name FROM sqlite_master WHERE type='view'").fetchall()
    view_names = {v[0] for v in views}
    assert "record_v" in view_names
    assert "session_v" in view_names
    assert "lap_v" in view_names
    conn.close()


def test_all_message_types_generate_valid_tables(tmp_path):
    schema = generate_full_schema()
    db_path = tmp_path / "all_tables.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(schema)
    conn.close()


def test_weather_hourly_table_and_view_columns(tmp_path):
    schema = generate_full_schema()
    db_path = tmp_path / "weather.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(schema)

    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    assert "weather_hourly" in tables

    wh_cols = {r[1] for r in conn.execute("PRAGMA table_info(weather_hourly)").fetchall()}
    assert {
        "file_hash",
        "hour_timestamp",
        "temperature_c",
        "apparent_temperature_c",
        "relativehumidity_pct",
    } <= wh_cols

    cur = conn.execute("SELECT * FROM session_v LIMIT 0")
    view_cols = {d[0] for d in cur.description}
    assert "weather_temperature_c" in view_cols
    assert "weather_apparent_temperature_c" in view_cols
    assert "weather_relativehumidity_pct" in view_cols
    conn.close()


def test_stress_level_time_index(db):
    names = {
        row["name"] for row in db.conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
    }
    assert "idx_stress_level_time" in names


def test_daily_steps_v_sums_activity_types(db):
    db.insert_rows(
        "monitoring",
        [
            {
                "file_hash": "m1",
                "timestamp": 1000,
                "activity_type": "walking",
                "distance": 100.0,
                "steps": 50,
                "active_calories": 5,
            },
            {
                "file_hash": "m1",
                "timestamp": 2000,
                "activity_type": "walking",
                "distance": 500.0,
                "steps": 400,
                "active_calories": 20,
            },
            {
                "file_hash": "m1",
                "timestamp": 1500,
                "activity_type": "running",
                "distance": 300.0,
                "steps": 200,
                "active_calories": 30,
            },
        ],
    )
    db.conn.commit()
    row = db.conn.execute(
        "SELECT total_distance_m, total_steps, total_active_calories FROM daily_steps_v"
    ).fetchone()
    assert row["total_distance_m"] == 800.0
    assert row["total_steps"] == 600
    assert row["total_active_calories"] == 50


def test_sleep_assessment_v_tz_offset(db):
    db.insert_rows("sleep_assessment", [{"file_hash": "s1", "overall_sleep_score": 80}])
    db.insert_rows(
        "sleep_level",
        [{"file_hash": "s1", "timestamp": 100000}, {"file_hash": "s1", "timestamp": 130000}],
    )
    db.insert_rows(
        "monitoring_info",
        [{"file_hash": "s1", "timestamp": 120000, "local_timestamp": 120000 - 14400}],
    )
    db.log_import("s1", "/Sleep/x.fit", "Sleep_x", "Sleep", 10, 1)
    db.refresh_tz_offsets()
    db.conn.commit()
    row = db.conn.execute(
        "SELECT tz_offset_seconds, sleep_start, sleep_end FROM sleep_assessment_v"
    ).fetchone()
    assert row["tz_offset_seconds"] == -14400
    assert row["sleep_start"] == 100000
    assert row["sleep_end"] == 130000


def test_sleep_hours_exclude_time_awake(db):
    db.log_import("s1", "/Sleep/x.fit", "Sleep_x", "Sleep", 10, 1)
    db.insert_rows("sleep_assessment", [{"file_hash": "s1", "overall_sleep_score": 80}])
    levels = [(0, "light"), (3600, "awake"), (5400, "deep"), (9000, "rem"), (12600, "awake")]
    db.insert_rows(
        "sleep_level",
        [{"file_hash": "s1", "timestamp": ts, "sleep_level": level} for ts, level in levels],
    )
    db.conn.commit()
    row = db.conn.execute("SELECT sleep_hours FROM sleep_assessment_v").fetchone()
    assert row["sleep_hours"] == 3.0


def test_session_v_weather_join_matches_hour(tmp_path):
    schema = generate_full_schema()
    db_path = tmp_path / "weather_join.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(schema)

    conn.execute(
        "INSERT INTO _import_log (file_hash, file_path, file_id, file_dir) "
        "VALUES ('h1', '/x', 'fid1', 'dir')"
    )
    conn.execute(
        "INSERT INTO session (file_hash, timestamp, start_time, total_elapsed_time) "
        "VALUES (?, ?, ?, ?)",
        ("h1", 1700003600, 1700001900, 600),
    )
    conn.execute(
        "INSERT INTO weather_hourly (file_hash, hour_timestamp, temperature_c) VALUES (?, ?, ?)",
        ("h1", 1700001900 // 3600 * 3600, 13.5),
    )
    conn.execute(
        "INSERT INTO weather_hourly (file_hash, hour_timestamp, temperature_c) VALUES (?, ?, ?)",
        ("h1", (1700001900 // 3600 + 1) * 3600, 99.0),
    )

    row = conn.execute(
        "SELECT weather_temperature_c FROM session_v WHERE file_id='fid1'"
    ).fetchone()
    assert row[0] == 13.5
    conn.close()


def test_session_v_weather_averages_over_activity_duration(tmp_path):
    schema = generate_full_schema()
    db_path = tmp_path / "weather_avg.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(schema)

    conn.execute(
        "INSERT INTO _import_log (file_hash, file_path, file_id, file_dir) "
        "VALUES ('h2', '/y', 'fid2', 'dir')"
    )
    start = 1700001900
    duration = 3 * 3600 + 1200
    conn.execute(
        "INSERT INTO session (file_hash, timestamp, start_time, total_elapsed_time) "
        "VALUES (?, ?, ?, ?)",
        ("h2", start + duration, start, duration),
    )
    base_hour = start // 3600 * 3600
    for i, temp in enumerate([10.0, 12.0, 14.0, 16.0]):
        conn.execute(
            "INSERT INTO weather_hourly (file_hash, hour_timestamp, temperature_c, "
            "apparent_temperature_c, relativehumidity_pct) VALUES (?, ?, ?, ?, ?)",
            ("h2", base_hour + i * 3600, temp, temp + 1, 50.0 + i),
        )
    conn.execute(
        "INSERT INTO weather_hourly (file_hash, hour_timestamp, temperature_c) VALUES (?, ?, ?)",
        ("h2", base_hour + 5 * 3600, 99.0),
    )

    row = conn.execute(
        "SELECT weather_temperature_c, weather_apparent_temperature_c, "
        "weather_relativehumidity_pct FROM session_v WHERE file_id='fid2'"
    ).fetchone()
    weights = [900, 3600, 3600, 3600]
    total = sum(weights)
    assert row[0] == pytest.approx(
        sum(t * w for t, w in zip([10.0, 12.0, 14.0, 16.0], weights)) / total
    )
    assert row[1] == pytest.approx(
        sum(t * w for t, w in zip([11.0, 13.0, 15.0, 17.0], weights)) / total
    )
    assert row[2] == pytest.approx(
        sum(t * w for t, w in zip([50.0, 51.0, 52.0, 53.0], weights)) / total
    )
    conn.close()

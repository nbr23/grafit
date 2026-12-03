import logging
import sqlite3
import threading
from datetime import UTC, datetime, timedelta

import pytest
from fitparse.profile import FIELD_TYPES, MESSAGE_TYPES

from grafit.db import (
    ENUM_VALUES_META,
    FIELD_IDENTITY_META,
    LEGACY_OVERFLOW_TABLE,
    OVERFLOW_TABLE,
    Database,
    NewerSchemaError,
    write_lock,
)
from grafit.demo.fitwrite import FitWriter
from grafit.importer import import_file
from grafit.schema import generate_full_schema, schema_fingerprint, view_objects


def test_pragmas(db):
    row = db.conn.execute("PRAGMA journal_mode").fetchone()
    assert row["journal_mode"] == "wal"

    row = db.conn.execute("PRAGMA synchronous").fetchone()
    assert row["synchronous"] == 1  # NORMAL

    row = db.conn.execute("PRAGMA foreign_keys").fetchone()
    assert row["foreign_keys"] == 1


def test_table_columns_returns_columns(db):
    cols = db.table_columns("record")
    assert "import_id" in cols
    assert "_extra" in cols
    assert "timestamp" in cols
    assert "heart_rate" in cols


def test_table_columns_unknown_table(db):
    cols = db.table_columns("nonexistent_table_xyz")
    assert cols == set()


def test_insert_rows(db):
    rows = [
        {"import_id": 1, "timestamp": 1000, "heart_rate": 120},
        {"import_id": 1, "timestamp": 1001, "heart_rate": 125},
    ]
    db.insert_rows("record", rows)
    db.conn.commit()
    cursor = db.conn.execute("SELECT COUNT(*) as cnt FROM record")
    assert cursor.fetchone()["cnt"] == 2


def test_monitoring_files_missing_timestamp(db):
    rows = [
        {"import_id": 1, "timestamp": None, "timestamp_16": 34240, "heart_rate": 62},
        {"import_id": 1, "timestamp": 1000, "timestamp_16": None, "heart_rate": None},
        {"import_id": 1, "timestamp": None, "timestamp_16": 34300, "heart_rate": 61},
        {"import_id": 1, "timestamp": 1060, "timestamp_16": 34360, "heart_rate": 59},
        {"import_id": 1, "timestamp": None, "timestamp_16": None, "heart_rate": None},
        {"import_id": 2, "timestamp": None, "timestamp_16": 34420, "heart_rate": 60},
    ]
    db.insert_rows("monitoring", rows)
    db.conn.commit()
    assert db.monitoring_files_missing_timestamp() == {1}


def test_is_imported(db):
    assert not db.is_imported("hash123")
    db.log_import("hash123", "/path/to/file.fit", "file_id", "Activity", 1024, 100)
    db.conn.commit()
    assert db.is_imported("hash123")


def test_purge_file(db):
    import_id = db.log_import("abc", "/a.fit", "fid", "Activity", 100, 1)
    db.insert_rows("record", [{"import_id": import_id, "timestamp": 1000}])
    db.conn.commit()
    count = db.purge_file("abc")
    assert count >= 1
    assert not db.is_imported("abc")


def test_purge_file_of_an_unknown_hash_removes_nothing(db):
    db.insert_rows("record", [{"import_id": 1, "timestamp": 1000}])
    assert db.purge_file("nonexistent") == 0
    assert db.conn.execute("SELECT COUNT(*) FROM record").fetchone()[0] == 1


def test_purge_file_keeps_weather_for_the_next_import(db):
    import_id = db.log_import("abc", "/a.fit", "fid", "Activity", 100, 1)
    db.insert_rows("record", [{"import_id": import_id, "timestamp": 1000}])
    db.insert_rows(
        "weather_hourly",
        [{"import_id": import_id, "hour_timestamp": 3600, "temperature_c": 10.0}],
    )
    db.conn.commit()
    db.purge_file("abc")
    cursor = db.conn.execute("SELECT COUNT(*) as cnt FROM weather_hourly")
    assert cursor.fetchone()["cnt"] == 1
    cursor = db.conn.execute("SELECT COUNT(*) as cnt FROM record")
    assert cursor.fetchone()["cnt"] == 0
    assert db.log_import("abc", "/a.fit", "fid", "Activity", 100, 1) == import_id


def test_log_import_keeps_the_key_of_a_relogged_file(db):
    first = db.log_import("abc", "/a.fit", "fid", "Activity", 100, 0, "error", "boom")
    again = db.log_import("abc", "/a.fit", "fid", "Activity", 100, 1)
    db.note_failed_reimport("abc", "disk full")
    third = db.log_import("abc", "/a.fit", "fid", "Activity", 100, 1)
    other = db.log_import("def", "/b.fit", "fid2", "Activity", 100, 1)
    row = db.conn.execute(
        "SELECT status, error_message, last_error FROM _import_log WHERE id = ?", (first,)
    )
    assert first == again == third != other
    assert tuple(row.fetchone()) == ("success", None, None)


def _keys(db, table):
    rows = db.conn.execute(
        f'SELECT import_id, timestamp FROM "{table}" ORDER BY import_id, timestamp'
    )
    return [tuple(row) for row in rows]


def test_supersede_stale_imports_folds_uncovered_rows_and_archives_the_rest(db):
    path = "/garmin/Monitor/M1.FIT"
    a = db.log_import("A", path, "Monitor_M1", "Monitor", 100, 3)
    b = db.log_import("B", path, "Monitor_M1", "Monitor", 200, 2)
    db.log_import("C", path, "Monitor_M1", "Monitor", 300, 0, "error", "boom")
    loc = db.log_import("L", "/garmin/Location/Lctns.fit", "Location_Lctns", "Location", 50, 1)
    db.insert_rows(
        "monitoring",
        [
            {"import_id": a, "timestamp": 100, "heart_rate": 60, "_extra": '{"7":1}'},
            {"import_id": a, "timestamp": 200, "heart_rate": 61, "_extra": '{"7":2}'},
            {"import_id": a, "timestamp": 250, "heart_rate": 64, "_extra": None},
            {"import_id": a, "timestamp": None, "heart_rate": 62, "_extra": None},
            {"import_id": b, "timestamp": 200, "heart_rate": 61, "_extra": None},
            {"import_id": b, "timestamp": 300, "heart_rate": 63, "_extra": None},
        ],
    )
    db.insert_rows("weather_hourly", [{"import_id": a, "hour_timestamp": 3600}])
    db.insert_rows("location", [{"import_id": loc, "name": "2 May 9:00"}])
    db.conn.commit()

    assert db.supersede_stale_imports() == (1, 1, 4)

    logged = db.conn.execute("SELECT file_hash FROM _import_log ORDER BY id").fetchall()
    assert [row["file_hash"] for row in logged] == ["B", "C", "L"]
    assert _keys(db, "monitoring") == [(b, 100), (b, 200), (b, 300)]
    assert _keys(db, "_superseded_monitoring") == [(a, None), (a, 200), (a, 250)]
    extras = "SELECT timestamp, _extra FROM {} WHERE _extra IS NOT NULL"
    assert _stored(db, extras.format("monitoring")) == [(100, '{"7":1}')]
    assert _stored(db, extras.format("_superseded_monitoring")) == [(200, '{"7":2}')]
    assert db.conn.execute("SELECT import_id FROM _superseded_weather_hourly").fetchone()[0] == a
    archived_log = db.conn.execute("SELECT id, file_hash FROM _superseded_import_log").fetchone()
    assert tuple(archived_log) == (a, "A")
    assert db.conn.execute("SELECT import_id FROM location").fetchone()[0] == loc

    assert db.supersede_stale_imports() == (0, 0, 0)


def test_supersede_keeps_a_success_older_than_a_failing_version(db):
    a = db.log_import("A", "/m.fit", "Monitor_m", "Monitor", 100, 1)
    db.log_import("B", "/m.fit", "Monitor_m", "Monitor", 200, 0, "error", "boom")
    db.insert_rows("monitoring", [{"import_id": a, "timestamp": 100, "heart_rate": 60}])
    db.conn.commit()

    assert db.supersede_stale_imports() == (0, 0, 0)
    assert _keys(db, "monitoring") == [(a, 100)]


def test_archive_gains_columns_it_lacks(db):
    db.conn.execute('CREATE TABLE "_superseded_record" (id INTEGER, import_id INTEGER)')
    old = db.log_import("old", "/a.fit", "fid", "Activity", 100, 1)
    new = db.log_import("new", "/a.fit", "fid", "Activity", 100, 0)
    db.insert_rows("record", [{"import_id": old, "heart_rate": 120}])

    assert db.supersede(old, new) == (0, 1)

    row = db.conn.execute("SELECT import_id, heart_rate FROM _superseded_record").fetchone()
    assert tuple(row) == (old, 120)


def test_get_stats(db):
    db.insert_rows("record", [{"import_id": 1, "timestamp": 1000}])
    db.conn.commit()
    stats = db.get_stats()
    assert "record" in stats
    assert stats["record"] == 1


def test_transaction_rollback(db):
    try:
        with db.transaction():
            db.insert_rows("record", [{"import_id": 1, "timestamp": 1000}])
            raise ValueError("test error")
    except ValueError:
        pass
    cursor = db.conn.execute("SELECT COUNT(*) as cnt FROM record")
    assert cursor.fetchone()["cnt"] == 0


def test_transaction_takes_the_write_lock_up_front(db):
    other = sqlite3.connect(db.path, timeout=0)
    try:
        with db.transaction(), pytest.raises(sqlite3.OperationalError, match="locked"):
            other.execute("BEGIN IMMEDIATE")
    finally:
        other.close()


def test_transaction_joins_an_open_implicit_transaction(db):
    db.insert_rows("record", [{"import_id": 1, "timestamp": 1000}])
    with db.transaction():
        db.insert_rows("record", [{"import_id": 1, "timestamp": 2000}])
    assert not db.conn.in_transaction
    assert db.conn.execute("SELECT COUNT(*) FROM record").fetchone()[0] == 2


def test_write_lock_waits_for_the_holder(tmp_path, caplog):
    path = tmp_path / "fit.db"
    acquired = threading.Event()

    def second_command():
        with write_lock(path):
            acquired.set()

    with write_lock(path):
        waiter = threading.Thread(target=second_command)
        waiter.start()
        assert not acquired.wait(0.2)
    waiter.join(5)

    assert acquired.is_set()
    assert "Waiting for another grafit command" in caplog.text


def test_body_battery_views_exist(db):
    views = {
        row["name"] for row in db.conn.execute("SELECT name FROM sqlite_master WHERE type='view'")
    }
    assert "body_battery_v" in views
    assert "daily_body_battery_v" in views


def test_body_battery_view_maps_stress_level(db):
    import_id = db.log_import("abc", "/path/Monitor/x.fit", "Monitor_x", "Monitor", 1024, 1)
    db.insert_rows(
        "stress_level",
        [{"import_id": import_id, "stress_level_time": 1000, "body_battery": 73}],
    )
    db.conn.commit()

    row = db.conn.execute("SELECT timestamp, level, file_id FROM body_battery_v").fetchone()
    assert row["timestamp"] == 1000
    assert row["level"] == 73
    assert row["file_id"] == "Monitor_x"

    daily = db.conn.execute(
        "SELECT min_body_battery, max_body_battery, avg_body_battery, readings"
        " FROM daily_body_battery_v"
    ).fetchone()
    assert daily["min_body_battery"] == 73
    assert daily["max_body_battery"] == 73
    assert daily["readings"] == 1


def test_wrist_temperature_view_unnests_slots(db):
    import_ids = [
        db.log_import(f"wt{n}", f"/path/Metrics/W{n}.fit", f"Metrics_W{n}", "Metrics", 1024, 1)
        for n in range(3)
    ]
    db.insert_rows(
        "wrist_temperature",
        [
            {
                "import_id": import_ids[0],
                "timestamp": 9000,
                "start_time": 1800,
                "temperature": "[34.5,0.0,33.9,null]",
            },
            {
                "import_id": import_ids[1],
                "timestamp": 10000,
                "start_time": 5400,
                "temperature": "[34.1,null,30.2]",
            },
            {
                "import_id": import_ids[2],
                "timestamp": 20000,
                "start_time": 14400,
                "temperature": 29.8,
            },
        ],
    )
    db.conn.commit()

    rows = db.conn.execute(
        "SELECT time, celsius, file_id, device FROM wrist_temperature_v ORDER BY time"
    ).fetchall()

    assert [(row["time"], row["celsius"], row["file_id"]) for row in rows] == [
        (1800, 34.5, "Metrics_W0"),
        (5400, 34.1, "Metrics_W1"),
        (9000, 30.2, "Metrics_W1"),
        (14400, 29.8, "Metrics_W2"),
    ]
    assert {row["device"] for row in rows} == {"unknown"}


def test_running_load_views_keep_the_last_write(db):
    tuesday = datetime(2026, 11, 24, 12, tzinfo=UTC)
    week = 1925
    writes = [
        (tuesday, week, 0, 0.0, 21991),
        (tuesday, week, 5870, 5004.0, 23926),
        (tuesday + timedelta(hours=21), week, 5870, 5004.0, 23926),
        (tuesday + timedelta(hours=27), week, 9340, 7705.0, 23926),
        (tuesday + timedelta(days=6), week + 1, 0, 0.0, 23827),
    ]
    for n, (written, week_number, load, distance, tolerance) in enumerate(writes):
        import_id = db.log_import(
            f"rl{n}", f"/path/Metrics/R{n}.fit", f"Metrics_R{n}", "Metrics", 1024, 1
        )
        row = {
            "import_id": import_id,
            "timestamp": int(written.timestamp()),
            "week": week_number,
            "impact_load": load,
            "distance": distance,
            "running_tolerance": tolerance,
        }
        db.insert_rows("weekly_running_load", [row])
    db.conn.commit()

    weekly = db.conn.execute(
        "SELECT week_start, device, impact_load, distance_km, running_tolerance"
        " FROM weekly_running_load_v ORDER BY week_start, device"
    ).fetchall()
    assert [tuple(row) for row in weekly] == [
        ("2026-11-23", "*", 9340, 7.705, 23926),
        ("2026-11-23", "unknown", 9340, 7.705, 23926),
        ("2026-11-30", "*", 0, 0.0, 23827),
        ("2026-11-30", "unknown", 0, 0.0, 23827),
    ]
    daily = db.conn.execute(
        "SELECT day, week_start, impact_load, running_tolerance"
        " FROM daily_running_load_v WHERE device = 'unknown' ORDER BY day"
    ).fetchall()
    assert [tuple(row) for row in daily] == [
        ("2026-11-24", "2026-11-23", 5870, 23926),
        ("2026-11-25", "2026-11-23", 9340, 23926),
        ("2026-11-30", "2026-11-30", 0, 23827),
    ]


def test_reconcile_adds_missing_column(db):
    db.conn.execute("DROP VIEW body_battery_v")
    db.conn.execute("DROP VIEW daily_body_battery_v")
    db.conn.execute("DROP TABLE stress_level")
    db.conn.execute(
        "CREATE TABLE stress_level ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "import_id INTEGER NOT NULL, "
        "stress_level_value INTEGER, "
        "stress_level_time INTEGER)"
    )
    db.conn.commit()
    db._column_cache.clear()
    assert "body_battery" not in db.table_columns("stress_level")

    added = db.init_schema()

    assert ("stress_level", "body_battery") in added
    assert "body_battery" in db.table_columns("stress_level")
    db.conn.execute("SELECT level FROM body_battery_v").fetchall()


def test_init_schema_adds_column_before_creating_index(tmp_path):
    path = tmp_path / "fit.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE split (id INTEGER PRIMARY KEY AUTOINCREMENT, import_id INTEGER NOT NULL)"
        )

    with Database(path) as db:
        added = db.init_schema()
        assert ("split", "timestamp") in added
        assert "timestamp" in db.table_columns("split")
        assert db.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_split_timestamp'"
        ).fetchone()


def test_reconcile_noop_on_current_schema(db):
    assert db.reconcile_columns() == []


def test_init_schema_warns_on_drift(db, caplog):
    db._set_meta("schema_fingerprint", "stale-fingerprint")
    db.conn.execute("ALTER TABLE event DROP COLUMN score")
    db.conn.commit()
    with caplog.at_level(logging.WARNING, logger="grafit.db"):
        db.init_schema()
    assert any("Schema changed" in r.message for r in caplog.records)


def test_init_schema_stores_fingerprint(db):
    assert db._get_meta("schema_fingerprint") == schema_fingerprint()


def test_init_schema_no_warn_when_unchanged(db, caplog):
    with caplog.at_level(logging.WARNING, logger="grafit.db"):
        db.init_schema()
    assert not any("Schema changed" in r.message for r in caplog.records)


def _stored_views(db):
    return dict(db.conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'view'"))


def _traced(db):
    statements = []
    db.conn.set_trace_callback(statements.append)
    return statements


def _view_statements(statements):
    return [s for s in statements if s.lstrip().upper().startswith(("DROP VIEW", "CREATE VIEW"))]


def test_init_schema_leaves_unchanged_views_alone(db):
    statements = _traced(db)
    db.init_schema()
    assert statements
    assert _view_statements(statements) == []


def test_init_schema_replaces_only_changed_views(db, monkeypatch):
    views = view_objects()
    name, sql = views[1]
    changed = sql.replace(" AS\n", " AS\nSELECT * FROM (", 1) + ")"
    monkeypatch.setattr(
        "grafit.db.view_objects", lambda: [(n, changed if n == name else s) for n, s in views]
    )
    statements = _traced(db)
    db.init_schema()
    assert _stored_views(db)[name] == changed
    replaced = _view_statements(statements)
    assert replaced == [f'DROP VIEW IF EXISTS "{name}"', changed]
    assert "BEGIN IMMEDIATE" in statements[: statements.index(replaced[0])]


def test_view_changes_roll_back_together(db, monkeypatch):
    views = view_objects()
    before = _stored_views(db)
    name, sql = views[1]
    last, _ = views[-1]
    changed = sql.replace(" AS\n", " AS\nSELECT * FROM (", 1) + ")"
    broken = [
        (n, changed if n == name else f"CREATE VIEW {last} AS SELECT FROM" if n == last else s)
        for n, s in views
    ]
    monkeypatch.setattr("grafit.db.view_objects", lambda: broken)
    with pytest.raises(sqlite3.OperationalError):
        db.init_schema()
    assert _stored_views(db) == before


def test_purge_file_removes_raw_messages(db):
    import_id = db.log_import("abc", "/a.fit", "fid", "Activity", 100, 0, unknown_message_count=1)
    db.insert_rows(
        "_raw_message",
        [{"import_id": import_id, "mesg_num": 325, "seq": 0, "timestamp": 1000, "fields": "{}"}],
    )
    db.conn.commit()

    db.purge_file("abc")
    assert db.conn.execute("SELECT COUNT(*) FROM _raw_message").fetchone()[0] == 0


def test_init_schema_adds_tracking_columns_without_reporting_drift(tmp_path, caplog):
    path = tmp_path / "fit.db"
    with Database(path) as db:
        db.init_schema()
        db.conn.execute("DROP TABLE _import_log")
        db.conn.execute(
            "CREATE TABLE _import_log (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " file_hash TEXT NOT NULL UNIQUE, file_path TEXT NOT NULL, file_id TEXT NOT NULL,"
            " file_dir TEXT NOT NULL, file_size INTEGER, imported_at TEXT, message_count INTEGER,"
            " status TEXT NOT NULL DEFAULT 'success', error_message TEXT)"
        )
        db.conn.execute(
            "INSERT INTO _import_log (file_hash, file_path, file_id, file_dir)"
            " VALUES ('old', '/a.fit', 'fid', 'Activity')"
        )
        db.conn.commit()

    with Database(path) as db, caplog.at_level(logging.WARNING, logger="grafit.db"):
        assert db.init_schema() == []
        assert {
            "unknown_message_count",
            "last_error",
            "last_error_at",
            "grafit_version",
            "fitparse_version",
            "schema_fingerprint",
            "undecoded",
        } <= db.table_columns("_import_log")
        assert db.stale_imports() == {"old": {"unrecorded"}}
    assert not any("Schema changed" in r.message for r in caplog.records)


def test_only_successes_imported_without_provenance_are_unrecorded(db):
    db.log_import("legacy", "/a.fit", "a", "Activity", 1, 1)
    db.log_import(
        "current",
        "/b.fit",
        "b",
        "Activity",
        1,
        1,
        unknown_message_count=0,
        undecoded='{"messages":[],"fields":{}}',
    )
    db.log_import("failed", "/c.fit", "c", "Activity", 1, 0, "error", "bad header")
    db.conn.commit()

    assert db.stale_imports() == {"legacy": {"unrecorded"}}


_LEGACY_OVERFLOW_DDL = """CREATE TABLE _field_overflow (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_hash TEXT NOT NULL,
    message_type TEXT NOT NULL,
    timestamp INTEGER,
    field_name TEXT NOT NULL,
    field_value TEXT,
    field_units TEXT,
    field_type TEXT
);
CREATE INDEX idx__field_overflow_file_hash ON _field_overflow(file_hash);
CREATE INDEX idx__field_overflow_message_type ON _field_overflow(message_type);"""


def _legacy_database(path):
    tables = generate_full_schema().split("DROP VIEW IF EXISTS")[0]
    legacy = (
        tables.replace(",\n    _extra TEXT\n", "\n")
        .replace("import_id INTEGER NOT NULL", "file_hash TEXT NOT NULL")
        .replace("import_id", "file_hash")
    )
    with sqlite3.connect(path) as conn:
        conn.executescript(legacy + _LEGACY_OVERFLOW_DDL)
        conn.execute(
            "INSERT INTO _schema_meta (key, value)"
            " VALUES ('schema_version', '1.0.0'), ('array_encoding', 'json')"
        )
    conn.close()
    return Database(path)


def _overflow(file_hash, message_type, timestamp, name, value, field_type="field", units=None):
    return {
        "file_hash": file_hash,
        "message_type": message_type,
        "timestamp": timestamp,
        "field_name": name,
        "field_value": value,
        "field_units": units,
        "field_type": field_type,
    }


def _legacy_arrays(db):
    db.insert_rows(
        "session",
        [
            {"file_hash": "h", "avg_left_power_phase": "12.5,None,None,180.0"},
            {"file_hash": "h", "avg_left_power_phase": "None,None,None,None"},
        ],
    )
    db.insert_rows("workout", [{"file_hash": "h", "wkt_name": "Squats, Sit-Ups"}])
    db.insert_rows(
        "_field_overflow",
        [
            _overflow("h", "monitoring_info", None, "unknown_7", "10020,10020"),
            _overflow("h", "split", None, "unknown_51", "None,None"),
            _overflow("h", "workout", None, "unknown_99", "Tabata, round two"),
        ],
    )
    db._archive("session", "file_hash = ?", ("h",))
    db._set_meta("array_encoding", "legacy")
    db.conn.commit()


def _values(db, table, column):
    rows = db.conn.execute(f'SELECT "{column}" FROM "{table}" ORDER BY id').fetchall()
    return [row[0] for row in rows]


def test_init_schema_converts_legacy_arrays_to_json(tmp_path):
    with _legacy_database(tmp_path / "old.db") as db:
        _legacy_arrays(db)
        db.init_schema()

        assert _values(db, "session", "avg_left_power_phase") == ["[12.5,null,null,180.0]", None]
        assert _values(db, "_superseded_session", "avg_left_power_phase") == [
            "[12.5,null,null,180.0]",
            None,
        ]
        assert _values(db, "workout", "wkt_name") == ["Squats, Sit-Ups"]
        assert _values(db, "workout", "_extra") == ['{"99":"Tabata, round two"}']
        assert _values(db, LEGACY_OVERFLOW_TABLE, "field_value") == ["[10020,10020]"]
        assert _values(db, "_superseded_field_overflow", "field_name") == ["unknown_51"]
        assert db._get_meta("array_encoding") == "json"


def test_array_migration_runs_once(tmp_path):
    with _legacy_database(tmp_path / "old.db") as db:
        _legacy_arrays(db)
        db.init_schema()
        db.insert_rows("session", [{"import_id": 1, "avg_left_power_phase": "1.0,None"}])
        db.conn.commit()
        db.init_schema()

        assert _values(db, "session", "avg_left_power_phase")[-1] == "1.0,None"


BASE_TS = 1_700_000_000


def _legacy_rows(db):
    db.conn.execute("ALTER TABLE record ADD COLUMN retired_field INTEGER")
    db._column_cache.clear()
    a = db.log_import("A", "/Activity/a.fit", "Activity_a", "Activity", 1, 1)
    db.log_import("Z", "/Activity/z.fit", "Activity_z", "Activity", 1, 1)
    db.insert_rows("record", [{"file_hash": "Z", "timestamp": BASE_TS + 50, "heart_rate": 70}])
    db.insert_rows("_field_overflow", [_overflow("Z", "record", BASE_TS + 50, "unknown_9", "3")])
    for table in ("record", "_field_overflow", "_import_log"):
        db._archive(table, "file_hash = 'Z'")
        db.conn.execute(f"DELETE FROM {table} WHERE file_hash = 'Z'")
    db.insert_rows(
        "record",
        [
            {"file_hash": "A", "timestamp": BASE_TS + 100, "heart_rate": 90, "retired_field": 7},
            {"file_hash": "A", "timestamp": BASE_TS + 101, "heart_rate": 91},
            {"file_hash": "A", "timestamp": BASE_TS + 102, "heart_rate": 92},
            {"file_hash": "A", "timestamp": BASE_TS + 102, "heart_rate": 93},
            {"file_hash": "A", "timestamp": BASE_TS + 103, "heart_rate": 94},
            {"file_hash": "A", "timestamp": BASE_TS + 103, "heart_rate": 95},
            {"file_hash": "O", "timestamp": BASE_TS + 100, "heart_rate": 80},
            {"file_hash": "A", "timestamp": BASE_TS + 999, "heart_rate": 1},
        ],
    )
    deleted = db.conn.execute("SELECT MAX(id) FROM record").fetchone()[0]
    db.conn.execute("DELETE FROM record WHERE id = ?", (deleted,))
    db.insert_rows(
        "stress_level",
        [{"file_hash": "A", "stress_level_time": BASE_TS + ts} for ts in (10, 20, 30)],
    )
    db.insert_rows("device_settings", [{"file_hash": "A", "active_time_zone": 0}])
    db.insert_rows("sport", [{"file_hash": "A", "name": "Run"}, {"file_hash": "A", "name": "Bike"}])
    db.insert_rows("weather_hourly", [{"file_hash": "A", "hour_timestamp": 3600}])
    db.insert_rows(
        "_raw_message",
        [{"file_hash": "A", "mesg_num": 233, "seq": 0, "timestamp": None, "fields": "{}"}],
    )
    db.insert_rows(
        "_field_overflow",
        [
            _overflow("A", "record", BASE_TS + 100, "unknown_107", "5"),
            _overflow("A", "record", BASE_TS + 100, "power2", "250", "devfield", "W"),
            _overflow("A", "record", BASE_TS + 101, "unknown_107", "6"),
            _overflow("A", "record", BASE_TS + 102, "unknown_107", "7"),
            _overflow("A", "record", BASE_TS + 103, "unknown_107", "8"),
            _overflow("A", "record", BASE_TS + 103, "unknown_107", "9"),
            *(
                _overflow("A", "stress_level", None, f"unknown_{num}", str(value))
                for pair in ((40, 1), (41, 2), (42, 3))
                for num, value in zip((3, 4), pair)
            ),
            _overflow("A", "device_settings", None, "unknown_90", "b'\\x01\\x02'"),
            _overflow("A", "device_settings", None, "unknown_91", "[1,2]"),
            _overflow("A", "sport", None, "unknown_1", "9"),
        ],
    )
    db.conn.commit()
    return a, deleted


def test_a_legacy_database_is_rekeyed_without_losing_a_row(tmp_path):
    with _legacy_database(tmp_path / "old.db") as db:
        a, deleted = _legacy_rows(db)
        db.init_schema()

        assert db._legacy_tables() == []
        assert not db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
            " AND (sql LIKE '%file_hash%' OR name LIKE '\\_fold%' ESCAPE '\\')"
        ).fetchall()
        assert not db.table_columns(OVERFLOW_TABLE)
        z, orphan = (
            db.conn.execute(
                "SELECT id FROM _superseded_import_log WHERE file_hash = ? AND status = ?",
                (file_hash, status),
            ).fetchone()[0]
            for file_hash, status in (("Z", "success"), ("O", "orphaned"))
        )

        records = (
            "SELECT import_id, timestamp, heart_rate, retired_field, _extra FROM {} ORDER BY id"
        )
        assert _stored(db, records.format("record")) == [
            (a, BASE_TS + 100, 90, 7, '{"107":5,"dev:power2":[250,"W"]}'),
            (a, BASE_TS + 101, 91, None, '{"107":6}'),
            (a, BASE_TS + 102, 92, None, None),
            (a, BASE_TS + 102, 93, None, None),
            (a, BASE_TS + 103, 94, None, '{"107":8}'),
            (a, BASE_TS + 103, 95, None, '{"107":9}'),
            (orphan, BASE_TS + 100, 80, None, None),
        ]
        assert _stored(db, records.format("_superseded_record")) == [
            (z, BASE_TS + 50, 70, None, '{"9":3}')
        ]
        assert _values(db, "stress_level", "_extra") == [
            '{"3":40,"4":1}',
            '{"3":41,"4":2}',
            '{"3":42,"4":3}',
        ]
        assert _values(db, "device_settings", "_extra") == ['{"90":[1,2],"91":[1,2]}']
        assert _values(db, "sport", "_extra") == [None, None]
        assert _stored(
            db,
            "SELECT import_id, message_type, timestamp, field_name"
            f" FROM {LEGACY_OVERFLOW_TABLE} ORDER BY id",
        ) == [(a, "record", BASE_TS + 102, "unknown_107"), (a, "sport", None, "unknown_1")]
        assert _values(db, "_superseded_field_overflow", "id") == []
        assert _values(db, "weather_hourly", "import_id") == [a]
        assert _values(db, "_raw_message", "import_id") == [a]
        assert db.conn.execute("SELECT COUNT(*) FROM record_v").fetchone()[0] == 6
        assert db.stale_imports() == {"A": {"unrecorded", "overflow"}}
        assert db._get_meta("schema_version") == "2.0.0"
        db.insert_rows("record", [{"import_id": a, "timestamp": BASE_TS + 200}])
        assert db.conn.execute("SELECT MAX(id) FROM record").fetchone()[0] > deleted

        before = _stored(db, records.format("record"))
        db.init_schema()
        assert _stored(db, records.format("record")) == before

        db.set_aside(a)
        assert db.files_with_legacy_overflow() == set()


def test_rows_without_a_file_hash_keep_a_key(tmp_path):
    with _legacy_database(tmp_path / "old.db") as db:
        _legacy_rows(db)
        db.conn.execute("DROP TABLE hrv")
        db.conn.execute(
            "CREATE TABLE hrv (id INTEGER PRIMARY KEY AUTOINCREMENT, file_hash TEXT, time TEXT)"
        )
        db.conn.execute("INSERT INTO hrv (file_hash, time) VALUES (NULL, '[0.5]')")
        db.conn.execute("INSERT INTO _superseded_record (file_hash, heart_rate) VALUES (NULL, 60)")
        db.conn.commit()
        db._column_cache.clear()

        db.init_schema()

        stub = db.conn.execute(
            "SELECT id FROM _superseded_import_log WHERE file_hash = '' AND status = 'orphaned'"
        ).fetchall()
        assert len(stub) == 1
        assert _stored(db, "SELECT import_id, time FROM hrv") == [(stub[0][0], "[0.5]")]
        assert _stored(db, "SELECT import_id FROM _superseded_record WHERE heart_rate = 60") == [
            (stub[0][0],)
        ]


def test_a_failed_migration_leaves_the_database_as_it_was(tmp_path, monkeypatch):
    with _legacy_database(tmp_path / "old.db") as db:
        _legacy_rows(db)
        schema = _stored(db, "SELECT type, name, sql FROM sqlite_master ORDER BY type, name")
        overflow = _stored(db, "SELECT * FROM _field_overflow ORDER BY id")

        def fail(*args):
            raise sqlite3.IntegrityError("boom")

        monkeypatch.setattr(Database, "_fold_legacy_overflow", fail)
        with pytest.raises(sqlite3.IntegrityError):
            db.init_schema()
        monkeypatch.undo()
        db._column_cache.clear()

        assert (
            _stored(db, "SELECT type, name, sql FROM sqlite_master ORDER BY type, name") == schema
        )
        assert _stored(db, "SELECT * FROM _field_overflow ORDER BY id") == overflow
        db.init_schema()
        assert db._legacy_tables() == []


def test_leftovers_of_an_older_grafit_on_a_migrated_database_are_dropped(db, caplog):
    first = db.log_import("A", "/Activity/a.fit", "Activity_a", "Activity", 1, 1)
    second = db.log_import("B", "/Activity/b.fit", "Activity_b", "Activity", 1, 1)
    db.insert_rows(
        "weather_hourly",
        [
            {"import_id": first, "hour_timestamp": 3600},
            {"import_id": second, "hour_timestamp": 3600},
        ],
    )
    db.conn.commit()
    leftovers = ("weather_hourly", "plane_sighting", "_raw_message")
    for table in leftovers:
        db.conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "file_hash" TEXT')
    db.conn.executescript(_LEGACY_OVERFLOW_DDL)
    db._column_cache.clear()

    with caplog.at_level(logging.INFO, logger="grafit.db"):
        db.init_schema()

    assert all("file_hash" not in db.table_columns(table) for table in leftovers)
    assert not db.table_columns(OVERFLOW_TABLE)
    assert _stored(db, "SELECT import_id, hour_timestamp FROM weather_hourly ORDER BY id") == [
        (first, 3600),
        (second, 3600),
    ]
    assert "leftovers of an older grafit" in caplog.text
    assert "Migrated" not in caplog.text


def _schema_snapshot(db):
    return _stored(db, "SELECT type, name, sql FROM sqlite_master ORDER BY type, name")


def test_a_newer_major_schema_is_left_untouched(db):
    db._set_meta("schema_version", "3.0.0")
    db.conn.commit()
    db.conn.execute("ALTER TABLE weather_hourly ADD COLUMN file_hash TEXT")
    db._column_cache.clear()
    schema = _schema_snapshot(db)

    for write in (db.init_schema, lambda: db.purge_file("x")):
        with pytest.raises(NewerSchemaError, match=r"schema 3\.0\.0, this grafit writes 2\."):
            write()

    assert _schema_snapshot(db) == schema
    assert db._get_meta("schema_version") == "3.0.0"


def test_a_newer_minor_schema_is_initialised_and_keeps_its_version(db):
    db._set_meta("schema_version", "2.9.0")
    db.conn.commit()

    db.init_schema()

    assert db._get_meta("schema_version") == "2.9.0"


def test_superseding_a_migrated_file_archives_its_legacy_overflow(tmp_path):
    with _legacy_database(tmp_path / "old.db") as db:
        a, _ = _legacy_rows(db)
        db.init_schema()
        b = db.log_import("B", "/Activity/a.fit", "Activity_a", "Activity", 1, 1)

        db.supersede(a, b)

        assert _values(db, LEGACY_OVERFLOW_TABLE, "id") == []
        assert _stored(
            db, "SELECT import_id, field_name FROM _superseded_field_overflow ORDER BY id"
        ) == [(a, "unknown_107"), (a, "unknown_1")]


T0 = datetime(2026, 3, 17, 4, 0, tzinfo=UTC)


def _events_fit(path, *events, ends=None):
    writer = FitWriter()
    writer.add("file_id", type="activity", manufacturer="garmin", garmin_product="fr245")
    for offset, event in events:
        writer.add("event", timestamp=T0 + timedelta(seconds=offset), event=event)
    if ends is not None:
        writer.add("record", timestamp=T0 + timedelta(seconds=ends))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(writer.build())
    return path


def _profile(monkeypatch, type_name, changes):
    values = dict(FIELD_TYPES[type_name].values)
    for raw, name in changes.items():
        if name is None:
            values.pop(raw)
        else:
            values[raw] = name
    monkeypatch.setattr(FIELD_TYPES[type_name], "values", values)


def _stored(db, sql):
    return [tuple(row) for row in db.conn.execute(sql)]


def _events(db, table="event"):
    return _stored(db, f'SELECT event, typeof(event) FROM "{table}" ORDER BY timestamp')


def _product(db):
    return _stored(db, "SELECT garmin_product, typeof(garmin_product) FROM file_id")


def _hide_timer_and_fr245(monkeypatch):
    _profile(monkeypatch, "event", {0: None})
    _profile(monkeypatch, "garmin_product", {3076: None})


@pytest.mark.parametrize("forget_stored_maps", [False, True])
def test_numbers_stored_before_the_profile_named_them_take_the_name(
    tmp_path, monkeypatch, forget_stored_maps
):
    path = _events_fit(tmp_path / "Activity" / "a.fit", (0, "timer"))
    with Database(tmp_path / "enum.db") as db:
        _hide_timer_and_fr245(monkeypatch)
        db.init_schema()
        import_file(db, path)
        assert _events(db) == [("0", "text")]
        assert _product(db) == [(3076, "integer")]

        monkeypatch.undo()
        if forget_stored_maps:
            db.conn.execute(f"DELETE FROM _schema_meta WHERE key = '{ENUM_VALUES_META}'")
        db.init_schema()

        assert _events(db) == [("timer", "text")]
        assert _product(db) == [("fr245", "text")]


def test_a_name_the_profile_drops_reverts_to_the_number_a_fresh_import_stores(
    tmp_path, monkeypatch
):
    path = _events_fit(tmp_path / "Activity" / "a.fit", (0, "timer"))
    with Database(tmp_path / "enum.db") as db:
        db.init_schema()
        import_file(db, path)

        _hide_timer_and_fr245(monkeypatch)
        db.init_schema()
        migrated = _events(db), _product(db)
        import_file(db, path, force=True)

        assert migrated == (_events(db), _product(db)) == ([("0", "text")], [(3076, "integer")])


def test_renamed_values_follow_the_profile_in_live_and_archived_rows(tmp_path, monkeypatch):
    path = tmp_path / "Activity" / "a.fit"
    with Database(tmp_path / "enum.db") as db:
        _profile(monkeypatch, "event", {0: "old_timer"})
        db.init_schema()
        import_file(db, _events_fit(path, (0, "timer"), (1, "timer")))
        import_file(db, _events_fit(path, (0, "timer"), ends=5))
        assert _events(db, "_superseded_event") == [("old_timer", "text")] * 2

        _profile(monkeypatch, "event", {0: "new_timer"})
        db.init_schema()

        assert _events(db) == [("new_timer", "text")]
        assert _events(db, "_superseded_event") == [("new_timer", "text")] * 2


def test_swapped_names_do_not_clobber_each_other(tmp_path, monkeypatch):
    path = _events_fit(tmp_path / "Activity" / "a.fit", (0, "timer"), (1, "workout"))
    with Database(tmp_path / "enum.db") as db:
        db.init_schema()
        import_file(db, path)

        _profile(monkeypatch, "event", {0: "workout", 3: "timer"})
        db.init_schema()

        assert _events(db) == [("workout", "text"), ("timer", "text")]


def test_an_unchanged_profile_does_not_rescan_enum_columns(db, monkeypatch):
    def rescan(*args):
        raise AssertionError("rescanned")

    monkeypatch.setattr(Database, "_reresolve_enums", rescan)
    db.init_schema()


def _fit(path, *messages):
    writer = FitWriter()
    writer.add("file_id", type="activity", manufacturer="garmin")
    for name, fields in messages:
        writer.add(name, **fields)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(writer.build())
    return path


def _event(offset, **fields):
    return "event", {"timestamp": T0 + timedelta(seconds=offset), "event": "timer", **fields}


def _patch_field(monkeypatch, mesg_num, def_num, **attrs):
    field = MESSAGE_TYPES[mesg_num].fields[def_num]
    for name, value in attrs.items():
        monkeypatch.setattr(field, name, value)


def _column(db, table, column):
    return _stored(db, f'SELECT "{column}" FROM "{table}" ORDER BY id')


def test_a_renamed_field_moves_its_column_in_live_and_archived_rows(tmp_path, monkeypatch, caplog):
    path = tmp_path / "Activity" / "a.fit"
    first = _fit(path, _event(0, event_group=1), _event(1, event_group=2)).read_bytes()
    second = _fit(
        path, _event(0, event_group=1), ("record", {"timestamp": T0 + timedelta(seconds=5)})
    )
    second = second.read_bytes()
    with Database(tmp_path / "rename.db") as db:
        _patch_field(monkeypatch, 21, 4, name="group_number")
        db.init_schema()
        path.write_bytes(first)
        import_file(db, path)
        path.write_bytes(second)
        import_file(db, path)

        monkeypatch.undo()
        with caplog.at_level(logging.INFO, logger="grafit.db"):
            db.init_schema()
        assert "renamed 0 table(s) and 1 column(s)" in caplog.text
        assert "Schema changed" not in caplog.text
        assert "group_number" not in db.table_columns("event")
        assert "group_number" not in db.table_columns("_superseded_event")
        assert _column(db, "_superseded_event", "event_group") == [(1,), (2,)]
        migrated = _column(db, "event", "event_group")
        import_file(db, path, force=True)
        assert migrated == _column(db, "event", "event_group") == [(1,)]


def test_a_renamed_and_rescaled_field_stores_what_a_fresh_import_does(tmp_path, monkeypatch):
    path = _fit(tmp_path / "Location" / "Lctns.fit", ("location", {"name": "EWR", "altitude": 5.2}))
    with Database(tmp_path / "rescale.db") as db:
        _patch_field(monkeypatch, 29, 4, name="clock_time", scale=None, offset=None)
        db.init_schema()
        import_file(db, path)
        assert _column(db, "location", "clock_time") == [(2526,)]

        monkeypatch.undo()
        db.init_schema()
        assert "clock_time" not in db.table_columns("location")
        migrated = _column(db, "location", "altitude")
        import_file(db, path, force=True)
        assert migrated == _column(db, "location", "altitude")
        assert migrated[0][0] == pytest.approx(5.2)


def test_a_rescaled_array_is_rewritten_element_by_element(tmp_path, monkeypatch):
    path = _fit(tmp_path / "HRVStatus" / "a.fit", ("hrv", {"time": [0.5, 0.75]}))
    with Database(tmp_path / "rescale.db") as db:
        _patch_field(monkeypatch, 78, 0, scale=100)
        db.init_schema()
        import_file(db, path)
        assert _column(db, "hrv", "time") == [("[5.0,7.5]",)]

        monkeypatch.undo()
        db.init_schema()
        migrated = _column(db, "hrv", "time")
        import_file(db, path, force=True)
        assert migrated == _column(db, "hrv", "time") == [("[0.5,0.75]",)]


def test_a_scale_of_one_is_not_a_rescale(db, monkeypatch):
    def rescale(*args):
        raise AssertionError("rescaled")

    monkeypatch.setattr(Database, "_rescale_column", rescale)
    with monkeypatch.context() as m:
        _patch_field(m, 18, 142, scale=None)
        db.init_schema()
    db.init_schema()


def test_fields_that_swap_names_keep_their_values(tmp_path, monkeypatch):
    path = _fit(tmp_path / "Activity" / "a.fit", _event(0, score=3, opponent_score=1))
    with Database(tmp_path / "swap.db") as db:
        _patch_field(monkeypatch, 21, 7, name="opponent_score")
        _patch_field(monkeypatch, 21, 8, name="score")
        db.init_schema()
        import_file(db, path)
        assert _stored(db, "SELECT score, opponent_score FROM event") == [(1, 3)]

        monkeypatch.undo()
        db.init_schema()
        assert _stored(db, "SELECT score, opponent_score FROM event") == [(3, 1)]


def test_a_renamed_message_moves_its_tables_and_indexes(tmp_path, monkeypatch):
    path = tmp_path / "HRVStatus" / "a.fit"
    first = _fit(path, ("hrv", {"time": [0.5]}), ("hrv", {"time": [0.75]})).read_bytes()
    second = _fit(path, ("hrv", {"time": [0.5]})).read_bytes()
    with Database(tmp_path / "rename.db") as db:
        monkeypatch.setattr(MESSAGE_TYPES[78], "name", "old_hrv")
        db.init_schema()
        path.write_bytes(first)
        import_file(db, path)
        path.write_bytes(second)
        import_file(db, path)

        monkeypatch.undo()
        db.init_schema()
        tables = {row[0] for row in db.conn.execute("SELECT name FROM sqlite_master")}
        assert not {name for name in tables if "old_hrv" in name}
        assert {"hrv", "_superseded_hrv", "idx_hrv_import_id"} <= tables
        assert _stored(db, "SELECT name FROM sqlite_sequence WHERE name LIKE '%hrv'") == [("hrv",)]
        assert _column(db, "hrv", "time") == [(0.5,)]
        assert len(_column(db, "_superseded_hrv", "time")) == 2


def test_a_field_that_stops_and_starts_being_an_enum_stores_what_a_fresh_import_does(
    tmp_path, monkeypatch
):
    path = _events_fit(tmp_path / "Activity" / "a.fit", (0, "timer"))
    with Database(tmp_path / "enum.db") as db:
        db.init_schema()
        import_file(db, path)

        _patch_field(monkeypatch, 21, 0, type=FIELD_TYPES["event"].base_type)
        db.init_schema()
        migrated = _events(db)
        import_file(db, path, force=True)
        assert migrated == _events(db) == [("0", "text")]

        monkeypatch.undo()
        db.init_schema()
        assert _events(db) == [("timer", "text")]


def test_a_rename_onto_an_existing_column_is_skipped_with_a_warning(tmp_path, monkeypatch, caplog):
    path = _fit(tmp_path / "Activity" / "a.fit", _event(0, event_group=1))
    with Database(tmp_path / "rename.db") as db:
        _patch_field(monkeypatch, 21, 4, name="group_number")
        db.init_schema()
        import_file(db, path)
        db.conn.execute("ALTER TABLE event ADD COLUMN event_group INTEGER")

        monkeypatch.undo()
        with caplog.at_level(logging.WARNING, logger="grafit.db"):
            db.init_schema()

        assert "Not renaming event.group_number to event_group" in caplog.text
        assert _stored(db, "SELECT group_number, event_group FROM event") == [(1, None)]


def test_a_database_without_identities_records_them_and_renames_nothing(tmp_path, monkeypatch):
    path = _fit(tmp_path / "Activity" / "a.fit", _event(0, event_group=1))
    with Database(tmp_path / "rename.db") as db:
        _patch_field(monkeypatch, 21, 4, name="group_number")
        db.init_schema()
        import_file(db, path)
        db.conn.execute(f"DELETE FROM _schema_meta WHERE key = '{FIELD_IDENTITY_META}'")

        monkeypatch.undo()
        db.init_schema()

        assert _stored(db, "SELECT group_number, event_group FROM event") == [(1, None)]
        assert db._get_meta(FIELD_IDENTITY_META) is not None


def test_an_unchanged_profile_follows_nothing(db, monkeypatch):
    def follow(*args):
        raise AssertionError("followed")

    monkeypatch.setattr(Database, "_drop_views", follow)
    monkeypatch.setattr(Database, "_convert_columns", follow)
    assert db._get_meta(FIELD_IDENTITY_META) is not None
    db.init_schema()

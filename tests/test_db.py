import logging
import sqlite3

from grafit.db import Database
from grafit.schema import schema_fingerprint


def test_pragmas(db):
    row = db.conn.execute("PRAGMA journal_mode").fetchone()
    assert row["journal_mode"] == "wal"

    row = db.conn.execute("PRAGMA synchronous").fetchone()
    assert row["synchronous"] == 1  # NORMAL

    row = db.conn.execute("PRAGMA foreign_keys").fetchone()
    assert row["foreign_keys"] == 1


def test_table_columns_returns_columns(db):
    cols = db.table_columns("record")
    assert "file_hash" in cols
    assert "timestamp" in cols
    assert "heart_rate" in cols


def test_table_columns_unknown_table(db):
    cols = db.table_columns("nonexistent_table_xyz")
    assert cols == set()


def test_insert_rows(db):
    rows = [
        {"file_hash": "abc123", "timestamp": 1000, "heart_rate": 120},
        {"file_hash": "abc123", "timestamp": 1001, "heart_rate": 125},
    ]
    db.insert_rows("record", rows)
    db.conn.commit()
    cursor = db.conn.execute("SELECT COUNT(*) as cnt FROM record")
    assert cursor.fetchone()["cnt"] == 2


def test_monitoring_rows_missing_timestamp(db):
    rows = [
        {"file_hash": "abc", "timestamp": None, "timestamp_16": 34300, "heart_rate": 61},
        {"file_hash": "abc", "timestamp": 1000, "timestamp_16": 34360, "heart_rate": 59},
        {"file_hash": "abc", "timestamp": None, "timestamp_16": None, "heart_rate": None},
    ]
    db.insert_rows("monitoring", rows)
    db.conn.commit()
    assert db.monitoring_rows_missing_timestamp() == 1


def test_is_imported(db):
    assert not db.is_imported("hash123")
    db.log_import("hash123", "/path/to/file.fit", "file_id", "Activity", 1024, 100)
    db.conn.commit()
    assert db.is_imported("hash123")


def test_purge_file(db):
    db.insert_rows("record", [{"file_hash": "abc", "timestamp": 1000}])
    db.log_import("abc", "/a.fit", "fid", "Activity", 100, 1)
    db.conn.commit()
    count = db.purge_file("abc")
    assert count >= 1
    assert not db.is_imported("abc")


def test_purge_file_keeps_weather(db):
    db.insert_rows("record", [{"file_hash": "abc", "timestamp": 1000}])
    db.insert_rows(
        "weather_hourly",
        [{"file_hash": "abc", "hour_timestamp": 3600, "temperature_c": 10.0}],
    )
    db.log_import("abc", "/a.fit", "fid", "Activity", 100, 1)
    db.conn.commit()
    db.purge_file("abc")
    cursor = db.conn.execute("SELECT COUNT(*) as cnt FROM weather_hourly")
    assert cursor.fetchone()["cnt"] == 1
    cursor = db.conn.execute("SELECT COUNT(*) as cnt FROM record")
    assert cursor.fetchone()["cnt"] == 0


def test_get_stats(db):
    db.insert_rows("record", [{"file_hash": "abc", "timestamp": 1000}])
    db.conn.commit()
    stats = db.get_stats()
    assert "record" in stats
    assert stats["record"] == 1


def test_transaction_rollback(db):
    try:
        with db.transaction():
            db.insert_rows("record", [{"file_hash": "abc", "timestamp": 1000}])
            raise ValueError("test error")
    except ValueError:
        pass
    cursor = db.conn.execute("SELECT COUNT(*) as cnt FROM record")
    assert cursor.fetchone()["cnt"] == 0


def test_body_battery_views_exist(db):
    views = {
        row["name"] for row in db.conn.execute("SELECT name FROM sqlite_master WHERE type='view'")
    }
    assert "body_battery_v" in views
    assert "daily_body_battery_v" in views


def test_body_battery_view_maps_stress_level(db):
    db.insert_rows(
        "stress_level",
        [{"file_hash": "abc", "stress_level_time": 1000, "body_battery": 73}],
    )
    db.log_import("abc", "/path/Monitor/x.fit", "Monitor_x", "Monitor", 1024, 1)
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


def test_reconcile_adds_missing_column(db):
    db.conn.execute("DROP VIEW body_battery_v")
    db.conn.execute("DROP VIEW daily_body_battery_v")
    db.conn.execute("DROP TABLE stress_level")
    db.conn.execute(
        "CREATE TABLE stress_level ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "file_hash TEXT NOT NULL, "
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
            "CREATE TABLE split (id INTEGER PRIMARY KEY AUTOINCREMENT, file_hash TEXT NOT NULL)"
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

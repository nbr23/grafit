import logging
import sqlite3
import threading
from datetime import UTC, datetime, timedelta

import pytest
from fitparse.profile import FIELD_TYPES

from grafit.db import ENUM_VALUES_META, Database, write_lock
from grafit.demo.fitwrite import FitWriter
from grafit.importer import import_file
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


def test_monitoring_files_missing_timestamp(db):
    rows = [
        {"file_hash": "abc", "timestamp": None, "timestamp_16": 34240, "heart_rate": 62},
        {"file_hash": "abc", "timestamp": 1000, "timestamp_16": None, "heart_rate": None},
        {"file_hash": "abc", "timestamp": None, "timestamp_16": 34300, "heart_rate": 61},
        {"file_hash": "abc", "timestamp": 1060, "timestamp_16": 34360, "heart_rate": 59},
        {"file_hash": "abc", "timestamp": None, "timestamp_16": None, "heart_rate": None},
        {"file_hash": "def", "timestamp": None, "timestamp_16": 34420, "heart_rate": 60},
    ]
    db.insert_rows("monitoring", rows)
    db.conn.commit()
    assert db.monitoring_files_missing_timestamp() == {"abc"}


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


def _hashes(db, table):
    rows = db.conn.execute(
        f'SELECT file_hash, timestamp FROM "{table}" ORDER BY file_hash, timestamp'
    )
    return [tuple(row) for row in rows]


def test_supersede_stale_imports_folds_uncovered_rows_and_archives_the_rest(db):
    path = "/garmin/Monitor/M1.FIT"
    db.insert_rows(
        "monitoring",
        [
            {"file_hash": "A", "timestamp": 100, "heart_rate": 60},
            {"file_hash": "A", "timestamp": 200, "heart_rate": 61},
            {"file_hash": "A", "timestamp": 250, "heart_rate": 64},
            {"file_hash": "A", "timestamp": None, "heart_rate": 62},
            {"file_hash": "B", "timestamp": 200, "heart_rate": 61},
            {"file_hash": "B", "timestamp": 300, "heart_rate": 63},
        ],
    )
    db.insert_rows(
        "_field_overflow",
        [
            {"file_hash": "A", "message_type": "monitoring", "timestamp": 100, "field_name": "x"},
            {"file_hash": "A", "message_type": "monitoring", "timestamp": 200, "field_name": "x"},
        ],
    )
    db.insert_rows("weather_hourly", [{"file_hash": "A", "hour_timestamp": 3600}])
    db.insert_rows("location", [{"file_hash": "L", "name": "2 May 9:00"}])
    db.log_import("A", path, "Monitor_M1", "Monitor", 100, 3)
    db.log_import("B", path, "Monitor_M1", "Monitor", 200, 2)
    db.log_import("C", path, "Monitor_M1", "Monitor", 300, 0, "error", "boom")
    db.log_import("L", "/garmin/Location/Lctns.fit", "Location_Lctns", "Location", 50, 1)
    db.conn.commit()

    assert db.supersede_stale_imports() == (1, 2, 5)

    logged = db.conn.execute("SELECT file_hash FROM _import_log ORDER BY id").fetchall()
    assert [row["file_hash"] for row in logged] == ["B", "C", "L"]
    assert _hashes(db, "monitoring") == [("B", 100), ("B", 200), ("B", 300)]
    assert _hashes(db, "_superseded_monitoring") == [("A", None), ("A", 200), ("A", 250)]
    assert _hashes(db, "_field_overflow") == [("B", 100)]
    assert _hashes(db, "_superseded_field_overflow") == [("A", 200)]
    assert (
        db.conn.execute("SELECT file_hash FROM _superseded_weather_hourly").fetchall()[0][0] == "A"
    )
    assert db.conn.execute("SELECT file_hash FROM _superseded_import_log").fetchall()[0][0] == "A"
    assert db.conn.execute("SELECT file_hash FROM location").fetchall()[0][0] == "L"

    assert db.supersede_stale_imports() == (0, 0, 0)


def test_supersede_keeps_a_success_older_than_a_failing_version(db):
    db.insert_rows("monitoring", [{"file_hash": "A", "timestamp": 100, "heart_rate": 60}])
    db.log_import("A", "/m.fit", "Monitor_m", "Monitor", 100, 1)
    db.log_import("B", "/m.fit", "Monitor_m", "Monitor", 200, 0, "error", "boom")
    db.conn.commit()

    assert db.supersede_stale_imports() == (0, 0, 0)
    assert _hashes(db, "monitoring") == [("A", 100)]


def test_archive_gains_columns_it_lacks(db):
    db.conn.execute('CREATE TABLE "_superseded_record" (id INTEGER, file_hash TEXT)')
    db.insert_rows("record", [{"file_hash": "old", "heart_rate": 120}])
    db.log_import("old", "/a.fit", "fid", "Activity", 100, 1)

    assert db.supersede("old", "new") == (0, 1)

    row = db.conn.execute("SELECT file_hash, heart_rate FROM _superseded_record").fetchone()
    assert tuple(row) == ("old", 120)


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


def test_transaction_takes_the_write_lock_up_front(db):
    other = sqlite3.connect(db.path, timeout=0)
    try:
        with db.transaction(), pytest.raises(sqlite3.OperationalError, match="locked"):
            other.execute("BEGIN IMMEDIATE")
    finally:
        other.close()


def test_transaction_joins_an_open_implicit_transaction(db):
    db.insert_rows("record", [{"file_hash": "abc", "timestamp": 1000}])
    with db.transaction():
        db.insert_rows("record", [{"file_hash": "abc", "timestamp": 2000}])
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


def test_init_schema_removes_redundant_file_hash_indexes(db):
    tables = ("record", "monitoring", "plane_sighting", "weather_hourly")
    preserved = ("idx_location_file_hash", "idx__field_overflow_file_hash")
    before = {}
    for table in tables:
        db.conn.execute(f'CREATE INDEX "idx_{table}_file_hash" ON "{table}"(file_hash)')
        time_column = "hour_timestamp" if table == "weather_hourly" else "timestamp"
        db.insert_rows(table, [{"file_hash": "abc", time_column: 3600}])
        before[table] = db.conn.execute(f'SELECT * FROM "{table}"').fetchall()
    db.conn.commit()

    for _ in range(2):
        assert db.init_schema() == []
        names = {
            row["name"]
            for row in db.conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert set(preserved) <= names
        for table in tables:
            assert f"idx_{table}_file_hash" not in names
            assert db.conn.execute(f'SELECT * FROM "{table}"').fetchall() == before[table]
            indexes = db.conn.execute(f'PRAGMA index_list("{table}")').fetchall()
            columns = [
                [col["name"] for col in db.conn.execute(f'PRAGMA index_info("{idx["name"]}")')]
                for idx in indexes
            ]
            time_column = "hour_timestamp" if table == "weather_hourly" else "timestamp"
            assert ["file_hash", time_column] in columns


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


def test_purge_file_removes_raw_messages(db):
    db.insert_rows(
        "_raw_message",
        [{"file_hash": "abc", "mesg_num": 397, "seq": 0, "timestamp": 1000, "fields": "{}"}],
    )
    db.log_import("abc", "/a.fit", "fid", "Activity", 100, 0, unknown_message_count=1)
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


def _legacy_db(db):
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
            {
                "file_hash": "h",
                "message_type": "monitoring_info",
                "field_name": "unknown_7",
                "field_value": "10020,10020",
            },
            {
                "file_hash": "h",
                "message_type": "split",
                "field_name": "unknown_51",
                "field_value": "None,None",
            },
            {
                "file_hash": "h",
                "message_type": "workout",
                "field_name": "unknown_99",
                "field_value": "Tabata, round two",
            },
        ],
    )
    db._archive("session", "file_hash = ?", ("h",))
    db._set_meta("array_encoding", "legacy")
    db.conn.commit()


def _values(db, table, column):
    rows = db.conn.execute(f'SELECT "{column}" FROM "{table}" ORDER BY id').fetchall()
    return [row[0] for row in rows]


def test_init_schema_converts_legacy_arrays_to_json(db):
    _legacy_db(db)
    db.init_schema()

    assert _values(db, "session", "avg_left_power_phase") == ["[12.5,null,null,180.0]", None]
    assert _values(db, "_superseded_session", "avg_left_power_phase") == [
        "[12.5,null,null,180.0]",
        None,
    ]
    assert _values(db, "workout", "wkt_name") == ["Squats, Sit-Ups"]
    assert _values(db, "_field_overflow", "field_value") == ["[10020,10020]", "Tabata, round two"]
    assert _values(db, "_superseded_field_overflow", "field_name") == ["unknown_51"]
    assert db._get_meta("array_encoding") == "json"


def test_array_migration_runs_once(db):
    _legacy_db(db)
    db.init_schema()
    db.insert_rows("session", [{"file_hash": "h2", "avg_left_power_phase": "1.0,None"}])
    db.conn.commit()
    db.init_schema()

    assert _values(db, "session", "avg_left_power_phase")[-1] == "1.0,None"


T0 = datetime(2026, 3, 17, 4, 0, tzinfo=UTC)


def _events_fit(path, *events):
    writer = FitWriter()
    writer.add("file_id", type="activity", manufacturer="garmin", garmin_product="fr245")
    for offset, event in events:
        writer.add("event", timestamp=T0 + timedelta(seconds=offset), event=event)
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
        import_file(db, _events_fit(path, (0, "timer")))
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

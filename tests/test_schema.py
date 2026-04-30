import sqlite3

from grafit.schema import (
    generate_full_schema,
    generate_table_ddl,
    get_table_columns,
    _sqlite_type_for_field,
    _collect_columns,
)
from fitparse.profile import MESSAGE_TYPES


def test_generate_full_schema_is_valid_sql(tmp_path):
    schema = generate_full_schema()
    db_path = tmp_path / "schema_test.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(schema)
    tables = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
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


def test_session_table_has_sport_index():
    mt = MESSAGE_TYPES[18]
    ddl = generate_table_ddl("session", mt)
    assert "idx_session_sport" in ddl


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
    views = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='view'"
    ).fetchall()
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

from grafit.importer import (
    import_file,
    import_directory,
    file_hash,
    _convert_value,
    _generate_file_id,
)
from datetime import datetime, timezone
from pathlib import Path


def test_convert_value_naive_datetime_is_utc():
    assert _convert_value(datetime(2024, 1, 4, 13, 20, 43)) == 1704374443


def test_convert_value_aware_datetime():
    aware = datetime(2024, 1, 4, 13, 20, 43, tzinfo=timezone.utc)
    assert _convert_value(aware) == 1704374443


def test_file_hash_deterministic(sample_fit):
    h1 = file_hash(sample_fit)
    h2 = file_hash(sample_fit)
    assert h1 == h2
    assert len(h1) == 64


def test_generate_file_id():
    p = Path("/data/Activity/2024-01-04-13-20-43.fit")
    fid = _generate_file_id(p)
    assert "Activity" in fid
    assert "20240104" in fid


def test_import_single_file(db, sample_fit):
    result = import_file(db, sample_fit)
    assert result.status == "success"
    assert result.message_count > 0
    assert len(result.tables_affected) > 0


def test_import_deduplication(db, sample_fit):
    r1 = import_file(db, sample_fit)
    assert r1.status == "success"
    r2 = import_file(db, sample_fit)
    assert r2.status == "skipped"


def test_import_force(db, sample_fit):
    r1 = import_file(db, sample_fit)
    assert r1.status == "success"
    count1 = r1.message_count
    r2 = import_file(db, sample_fit, force=True)
    assert r2.status == "success"
    assert r2.message_count == count1


def test_import_nonexistent_file(db):
    result = import_file(db, "/nonexistent/file.fit")
    assert result.status == "error"


def test_import_stores_correct_types(db, sample_fit):
    import_file(db, sample_fit)
    cursor = db.conn.execute(
        "SELECT timestamp, position_lat, heart_rate, enhanced_speed "
        "FROM record WHERE position_lat IS NOT NULL LIMIT 1"
    )
    row = cursor.fetchone()
    assert row is not None
    assert isinstance(row["timestamp"], int)
    assert isinstance(row["position_lat"], int)
    assert isinstance(row["heart_rate"], int)
    assert isinstance(row["enhanced_speed"], float)


def test_import_session_data(db, sample_fit):
    import_file(db, sample_fit)
    cursor = db.conn.execute("SELECT sport, file_hash FROM session LIMIT 1")
    row = cursor.fetchone()
    assert row is not None
    assert row["sport"] is not None


def test_import_directory(db, sample_fit):
    result = import_directory(db, sample_fit.parent, recursive=False)
    assert result.files_processed > 0
    assert result.files_imported > 0


def test_views_after_import(db, sample_fit):
    import_file(db, sample_fit)
    cursor = db.conn.execute("SELECT file_id, sport FROM session_v LIMIT 1")
    row = cursor.fetchone()
    assert row is not None
    assert row["file_id"] is not None

    cursor = db.conn.execute("SELECT file_id FROM record_v LIMIT 1")
    row = cursor.fetchone()
    assert row is not None

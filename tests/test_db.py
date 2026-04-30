import sqlite3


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

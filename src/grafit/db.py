import logging
import sqlite3
from contextlib import contextmanager

from grafit.schema import (
    TZ_OFFSET_REFRESH_SQL,
    all_table_column_specs,
    generate_full_schema,
    schema_fingerprint,
)

logger = logging.getLogger(__name__)

PRAGMAS = [
    "PRAGMA journal_mode = WAL",
    "PRAGMA cache_size = -65536",
    "PRAGMA synchronous = NORMAL",
    "PRAGMA foreign_keys = ON",
    "PRAGMA temp_store = MEMORY",
]


class Database:
    def __init__(self, path):
        self.path = str(path)
        self._conn = None
        self._column_cache = {}

    def connect(self):
        self._conn = sqlite3.connect(self.path)
        self._conn.row_factory = sqlite3.Row
        for pragma in PRAGMAS:
            self._conn.execute(pragma)
        return self

    def close(self):
        if self._conn:
            self._conn.close()
            self._conn = None
        self._column_cache.clear()

    def __enter__(self):
        return self.connect()

    def __exit__(self, *exc):
        self.close()

    @property
    def conn(self):
        if self._conn is None:
            raise RuntimeError("Database not connected")
        return self._conn

    def init_schema(self):
        added = self.reconcile_columns()
        self.conn.executescript(generate_full_schema())
        self._column_cache.clear()
        self.refresh_tz_offsets()
        previous = self._get_meta("schema_fingerprint")
        current = schema_fingerprint()
        if previous is not None and previous != current:
            logger.warning(
                "Schema changed since last run (fitparse upgrade?). Added %d column(s) "
                "across %d table(s). Existing rows are NULL for new columns — re-import "
                "with --force or rebuild the DB to backfill history.",
                len(added),
                len({t for t, _ in added}),
            )
        self._set_meta("schema_version", "1.0.0")
        self._set_meta("schema_fingerprint", current)
        self.conn.commit()
        return added

    def reconcile_columns(self):
        self._column_cache.clear()
        added = []
        for table, cols in all_table_column_specs().items():
            actual = self.table_columns(table)
            if not actual:
                continue
            for name, sqltype in cols:
                if name not in actual:
                    self.conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {sqltype}')
                    added.append((table, name))
        if added:
            self._column_cache.clear()
        return added

    def refresh_tz_offsets(self):
        self.conn.execute("DELETE FROM _tz_offset")
        self.conn.execute(TZ_OFFSET_REFRESH_SQL)

    def _get_meta(self, key):
        cursor = self.conn.execute("SELECT value FROM _schema_meta WHERE key = ?", (key,))
        row = cursor.fetchone()
        return row["value"] if row else None

    def _set_meta(self, key, value):
        self.conn.execute(
            """INSERT INTO _schema_meta (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = strftime('%Y-%m-%dT%H:%M:%S','now')""",
            (key, value),
        )

    @contextmanager
    def transaction(self):
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def table_columns(self, table_name):
        if table_name not in self._column_cache:
            try:
                cursor = self.conn.execute(f'PRAGMA table_info("{table_name}")')
                self._column_cache[table_name] = {row["name"] for row in cursor.fetchall()}
            except sqlite3.OperationalError:
                self._column_cache[table_name] = set()
        return self._column_cache[table_name]

    def insert_rows(self, table_name, rows):
        if not rows:
            return
        columns = sorted(rows[0].keys())
        placeholders = ", ".join("?" for _ in columns)
        col_names = ", ".join(f'"{c}"' for c in columns)
        sql = f'INSERT INTO "{table_name}" ({col_names}) VALUES ({placeholders})'
        values = [tuple(row.get(c) for c in columns) for row in rows]
        self.conn.executemany(sql, values)

    def is_imported(self, file_hash):
        cursor = self.conn.execute(
            "SELECT 1 FROM _import_log WHERE file_hash = ? AND status = 'success'",
            (file_hash,),
        )
        return cursor.fetchone() is not None

    def log_import(
        self,
        file_hash,
        file_path,
        file_id,
        file_dir,
        file_size,
        message_count,
        status="success",
        error_message=None,
    ):
        self.conn.execute(
            """INSERT OR REPLACE INTO _import_log
            (file_hash, file_path, file_id, file_dir, file_size, message_count, status, error_message)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                file_hash,
                file_path,
                file_id,
                file_dir,
                file_size,
                message_count,
                status,
                error_message,
            ),
        )

    def purge_file(self, file_hash):
        tables = self._get_all_data_tables()
        count = 0
        with self.transaction():
            for table in tables:
                if table == "weather_hourly":
                    continue
                cols = self.table_columns(table)
                if "file_hash" in cols:
                    cursor = self.conn.execute(
                        f'DELETE FROM "{table}" WHERE file_hash = ?', (file_hash,)
                    )
                    count += cursor.rowcount
            self.conn.execute("DELETE FROM _import_log WHERE file_hash = ?", (file_hash,))
            self.conn.execute("DELETE FROM _field_overflow WHERE file_hash = ?", (file_hash,))
            self.refresh_tz_offsets()
        return count

    def monitoring_rows_missing_timestamp(self):
        cursor = self.conn.execute(
            "SELECT COUNT(*) FROM monitoring WHERE timestamp IS NULL AND timestamp_16 IS NOT NULL"
        )
        return cursor.fetchone()[0]

    def get_stats(self):
        tables = self._get_all_data_tables()
        stats = {}
        for table in sorted(tables):
            try:
                cursor = self.conn.execute(f'SELECT COUNT(*) as cnt FROM "{table}"')
                row = cursor.fetchone()
                cnt = row["cnt"] if row else 0
                if cnt > 0:
                    stats[table] = cnt
            except sqlite3.OperationalError:
                continue
        return stats

    def _get_all_data_tables(self):
        cursor = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name NOT LIKE '\\_%%' ESCAPE '\\'"
            " AND name != 'sqlite_sequence'",
        )
        return [row["name"] for row in cursor.fetchall()]

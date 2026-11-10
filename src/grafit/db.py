import json
import logging
import math
import sqlite3
from collections import defaultdict
from contextlib import contextmanager

try:
    import fcntl
except ImportError:
    fcntl = None

from fitparse.profile import MESSAGE_TYPES

from grafit import package_version
from grafit.schema import (
    MIN_ABSOLUTE_TIMESTAMP,
    RESERVED_COLUMNS,
    TZ_OFFSET_REFRESH_SQL,
    all_table_column_specs,
    date_time_columns,
    enum_columns,
    enum_value_maps,
    generate_full_schema,
    newly_documented,
    schema_fingerprint,
    string_columns,
    tracking_table_column_specs,
)

logger = logging.getLogger(__name__)

PRAGMAS = [
    "PRAGMA journal_mode = WAL",
    "PRAGMA cache_size = -65536",
    "PRAGMA synchronous = NORMAL",
    "PRAGMA foreign_keys = ON",
    "PRAGMA temp_store = MEMORY",
]

ARCHIVE_PREFIX = "_superseded_"
RAW_MESSAGE_TABLE = "_raw_message"
SET_ASIDE_SUFFIX = ":previous"
_IMPORTED = "('success', 'partial')"
OVERFLOW_TABLE = "_field_overflow"
ENUM_VALUES_META = "enum_values"
_LEGACY_ARRAY = "{col} LIKE '%,%' AND {col} NOT LIKE '[%'"
_LEGACY_ALL_NULL = (
    "field_value LIKE '%,%' AND replace(replace(field_value, 'None', ''), ',', '') = ''"
)


def encode_array(elements):
    elements = [None if isinstance(e, float) and not math.isfinite(e) else e for e in elements]
    if all(e is None for e in elements):
        return None
    return json.dumps(elements, separators=(",", ":"), allow_nan=False, default=str)


def _enum_rewrites(old, new):
    rewrites = {}
    for raw in old.keys() | new.keys():
        before, after = old.get(raw, int(raw)), new.get(raw, int(raw))
        if before != after:
            rewrites[before] = after
    return rewrites


def _stored_enum_key(value):
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return value


def _legacy_element(text):
    if text == "None":
        return None
    for parse in (int, float):
        try:
            return parse(text)
        except ValueError:
            pass
    return text


def _legacy_elements(value):
    return [_legacy_element(part) for part in value.split(",")]


# Never unlink the lock file: a waiter would then hold a lock on the orphaned inode while
# the next command creates and locks a fresh file at the same path.
@contextmanager
def write_lock(db_path):
    if fcntl is None:
        yield
        return
    with open(f"{db_path}.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.warning("Waiting for another grafit command on %s...", db_path)
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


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
        self._add_missing_columns(tracking_table_column_specs())
        added = self.reconcile_columns()
        self.conn.executescript(generate_full_schema())
        self._column_cache.clear()
        self.refresh_tz_offsets()
        previous = self._get_meta("schema_fingerprint")
        current = schema_fingerprint()
        if previous is not None and previous != current:
            logger.warning(
                "Schema changed since last run (fitparse upgrade?). Added %d column(s) "
                "across %d table(s). Existing rows are NULL for new columns — run "
                "grafit import --reimport-stale to backfill the files that hold them.",
                len(added),
                len({t for t, _ in added}),
            )
        self._refresh_enum_values()
        if self._get_meta("array_encoding") != "json":
            converted = self._migrate_array_encoding()
            if converted:
                logger.info("Converted %d array value(s) to JSON", converted)
            self._set_meta("array_encoding", "json")
        self._set_meta("schema_version", "1.0.0")
        self._set_meta("schema_fingerprint", current)
        self.conn.commit()
        return added

    def _refresh_enum_values(self):
        stored = self._get_meta(ENUM_VALUES_META)
        previous = json.loads(stored) if stored is not None else None
        current = enum_value_maps()
        if previous == current:
            return
        renamed = self._reresolve_enums(previous, current)
        if renamed:
            logger.info("Renamed %d enum value(s) to match the FIT profile", renamed)
        self._set_meta(ENUM_VALUES_META, json.dumps(current, sort_keys=True))

    def _reresolve_enums(self, previous, current):
        rewrites = {}
        for type_name, values in current.items():
            old = {} if previous is None else previous.get(type_name, {})
            if previous is None or old != values:
                rewrites[type_name] = _enum_rewrites(old, values)
        renamed = 0
        for table, columns in enum_columns().items():
            for column, type_name in columns.items():
                if rewrites.get(type_name):
                    for target in (table, ARCHIVE_PREFIX + table):
                        if column in self.table_columns(target):
                            renamed += self._rewrite_enum_column(
                                target, column, rewrites[type_name]
                            )
        return renamed

    def _rewrite_enum_column(self, table, column, rewrites):
        q = f'"{column}"'
        stored = self.conn.execute(
            f'SELECT DISTINCT {q} FROM "{table}" WHERE {q} IS NOT NULL'
        ).fetchall()
        hits = {}
        for (value,) in stored:
            key = _stored_enum_key(value)
            if key in rewrites:
                hits[key] = rewrites[key]
        if not hits:
            return 0
        cases = " ".join("WHEN ? THEN ?" for _ in hits)
        placeholders = ", ".join("?" for _ in hits)
        params = [p for pair in hits.items() for p in pair] + list(hits)
        return self.conn.execute(
            f'UPDATE "{table}" SET {q} = CASE {q} {cases} END WHERE {q} IN ({placeholders})',
            params,
        ).rowcount

    def _migrate_array_encoding(self):
        strings = string_columns()
        converted = 0
        for mt in MESSAGE_TYPES.values():
            skip = RESERVED_COLUMNS | strings.get(mt.name, set())
            for table in (mt.name, ARCHIVE_PREFIX + mt.name):
                columns = sorted(self.table_columns(table) - skip)
                if columns:
                    converted += self._migrate_table_arrays(table, columns)
        converted += self._migrate_overflow_arrays(OVERFLOW_TABLE, strings, archive=True)
        archived_overflow = ARCHIVE_PREFIX + OVERFLOW_TABLE.lstrip("_")
        if self.table_columns(archived_overflow):
            converted += self._migrate_overflow_arrays(archived_overflow, strings, archive=False)
        return converted

    def _migrate_table_arrays(self, table, columns):
        quoted = [f'"{c}"' for c in columns]
        where = " OR ".join(
            f"(typeof({q}) = 'text' AND {_LEGACY_ARRAY.format(col=q)})" for q in quoted
        )
        rows = self.conn.execute(
            f'SELECT id, {", ".join(quoted)} FROM "{table}" WHERE {where}'
        ).fetchall()
        updates = defaultdict(list)
        for row in rows:
            for column in columns:
                value = row[column]
                if isinstance(value, str) and "," in value and not value.startswith("["):
                    updates[column].append((encode_array(_legacy_elements(value)), row["id"]))
        for column, params in updates.items():
            self.conn.executemany(f'UPDATE "{table}" SET "{column}" = ? WHERE id = ?', params)
        return sum(len(params) for params in updates.values())

    def _migrate_overflow_arrays(self, table, strings, archive):
        has_all_null = self.conn.execute(
            f'SELECT 1 FROM "{table}" WHERE {_LEGACY_ALL_NULL} LIMIT 1'
        ).fetchone()
        if not has_all_null:
            converted = 0
        elif archive:
            self._archive(table, _LEGACY_ALL_NULL)
            converted = self.conn.execute(
                f'DELETE FROM "{table}" WHERE {_LEGACY_ALL_NULL}'
            ).rowcount
        else:
            converted = self.conn.execute(
                f'UPDATE "{table}" SET field_value = NULL WHERE {_LEGACY_ALL_NULL}'
            ).rowcount
        rows = self.conn.execute(
            f'SELECT id, message_type, field_name, field_value FROM "{table}"'
            f" WHERE {_LEGACY_ARRAY.format(col='field_value')}"
        ).fetchall()
        params = []
        for row in rows:
            if row["field_name"] in strings.get(row["message_type"], ()):
                continue
            elements = _legacy_elements(row["field_value"])
            if any(isinstance(e, str) for e in elements):
                continue
            params.append((encode_array(elements), row["id"]))
        self.conn.executemany(f'UPDATE "{table}" SET field_value = ? WHERE id = ?', params)
        return converted + len(params)

    def reconcile_columns(self):
        return self._add_missing_columns(all_table_column_specs())

    def _add_missing_columns(self, specs):
        self._column_cache.clear()
        added = []
        for table, cols in specs.items():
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
        if not self.conn.in_transaction:
            self.conn.execute("BEGIN IMMEDIATE")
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
            f"SELECT 1 FROM _import_log WHERE file_hash = ? AND status IN {_IMPORTED}",
            (file_hash,),
        )
        return cursor.fetchone() is not None

    def is_logged(self, file_hash):
        cursor = self.conn.execute("SELECT 1 FROM _import_log WHERE file_hash = ?", (file_hash,))
        return cursor.fetchone() is not None

    def previous_imports(self, file_path, file_hash):
        cursor = self.conn.execute(
            "SELECT file_hash FROM _import_log WHERE file_path = ? AND file_hash != ?"
            " ORDER BY id DESC",
            (file_path, file_hash),
        )
        return [row["file_hash"] for row in cursor.fetchall()]

    def set_aside(self, file_hash):
        staged = file_hash + SET_ASIDE_SUFFIX
        for table in [*self._tables_holding(file_hash), "_field_overflow", RAW_MESSAGE_TABLE]:
            if table != "weather_hourly":
                self.conn.execute(
                    f'UPDATE "{table}" SET file_hash = ? WHERE file_hash = ?', (staged, file_hash)
                )
        return staged

    def supersede(self, old_hash, new_hash, archive=True, partial=False):
        # Only rows older than everything in the new version stay live: history rotated
        # off the front of the file. A row that merely changed inside the new version's
        # span (a session whose end time moved) would otherwise live on as a duplicate.
        start = self._earliest_timestamp(new_hash)
        # A truncated new version ends early, so what the old one has past its cut is kept too.
        end = self._timestamp_bound(new_hash, "MAX") if partial else None
        # Must precede the message-table fold: once those rows move to new_hash, their
        # overflow rows would look covered and be archived instead of kept.
        folded = self._fold_overflow(old_hash, new_hash, start, end)
        folded += self._fold_raw(old_hash, new_hash, start, end)
        retired = 0
        for table in self._tables_holding(old_hash):
            if "timestamp" in self.table_columns(table):
                folded += self._fold(table, old_hash, new_hash, start, end)
            retired += self._retire(table, old_hash, archive)
        retired += self._retire("_field_overflow", old_hash, archive)
        retired += self._retire(RAW_MESSAGE_TABLE, old_hash, archive)
        self._retire("_import_log", old_hash, archive)
        return folded, retired

    def supersede_stale_imports(self):
        folded = retired = 0
        with self.transaction():
            stale = self.conn.execute(
                "SELECT old.file_hash AS old_hash, latest.file_hash AS new_hash,"
                " latest.status AS new_status"
                " FROM _import_log old JOIN _import_log latest"
                " ON latest.file_path = old.file_path AND latest.id > old.id"
                " WHERE latest.id = (SELECT MAX(id) FROM _import_log"
                f" WHERE file_path = old.file_path AND status IN {_IMPORTED})"
                " ORDER BY old.file_path, old.id DESC"
            ).fetchall()
            for row in stale:
                row_folded, row_retired = self.supersede(
                    row["old_hash"], row["new_hash"], partial=row["new_status"] == "partial"
                )
                folded += row_folded
                retired += row_retired
            if stale:
                self.refresh_tz_offsets()
        return len(stale), folded, retired

    def _holds(self, table, file_hash):
        cursor = self.conn.execute(
            f'SELECT 1 FROM "{table}" WHERE file_hash = ? LIMIT 1', (file_hash,)
        )
        return cursor.fetchone() is not None

    def _tables_holding(self, file_hash):
        return [
            table
            for table in self._get_all_data_tables()
            if "file_hash" in self.table_columns(table) and self._holds(table, file_hash)
        ]

    def _earliest_timestamp(self, file_hash):
        return self._timestamp_bound(file_hash, "MIN")

    def _timestamp_bound(self, file_hash, aggregate):
        bounds = [
            self.conn.execute(
                f'SELECT {aggregate}(timestamp) FROM "{table}" WHERE file_hash = ?', (file_hash,)
            ).fetchone()[0]
            for table in [*self._tables_holding(file_hash), RAW_MESSAGE_TABLE]
            if "timestamp" in self.table_columns(table)
        ]
        pick = min if aggregate == "MIN" else max
        return pick((ts for ts in bounds if ts is not None), default=None)

    # `id IN (...)` evaluates the whole set before any row is re-keyed, so a folded row
    # can't hide another old row that shares its timestamp.
    def _fold(self, table, old_hash, new_hash, start, end):
        cursor = self.conn.execute(
            f'UPDATE "{table}" SET file_hash = :new WHERE id IN ('
            f'SELECT o.id FROM "{table}" o'
            " WHERE o.file_hash = :old AND o.timestamp IS NOT NULL"
            " AND (:start IS NULL OR o.timestamp < :start OR o.timestamp > :end)"
            f' AND NOT EXISTS (SELECT 1 FROM "{table}" n'
            " WHERE n.file_hash = :new AND n.timestamp = o.timestamp))",
            {"old": old_hash, "new": new_hash, "start": start, "end": end},
        )
        return cursor.rowcount

    def _fold_overflow(self, old_hash, new_hash, start, end):
        message_types = self.conn.execute(
            "SELECT DISTINCT message_type FROM _field_overflow"
            " WHERE file_hash = ? AND timestamp IS NOT NULL",
            (old_hash,),
        ).fetchall()
        folded = 0
        for (message_type,) in message_types:
            if "timestamp" not in self.table_columns(message_type):
                continue
            cursor = self.conn.execute(
                "UPDATE _field_overflow SET file_hash = :new WHERE id IN ("
                "SELECT o.id FROM _field_overflow o"
                " WHERE o.file_hash = :old AND o.message_type = :type"
                " AND o.timestamp IS NOT NULL"
                " AND (:start IS NULL OR o.timestamp < :start OR o.timestamp > :end)"
                f' AND NOT EXISTS (SELECT 1 FROM "{message_type}" n'
                " WHERE n.file_hash = :new AND n.timestamp = o.timestamp))",
                {
                    "old": old_hash,
                    "new": new_hash,
                    "type": message_type,
                    "start": start,
                    "end": end,
                },
            )
            folded += cursor.rowcount
        return folded

    def _fold_raw(self, old_hash, new_hash, start, end):
        cursor = self.conn.execute(
            f"UPDATE {RAW_MESSAGE_TABLE} SET file_hash = :new WHERE id IN ("
            f"SELECT o.id FROM {RAW_MESSAGE_TABLE} o"
            " WHERE o.file_hash = :old AND o.timestamp IS NOT NULL"
            " AND (:start IS NULL OR o.timestamp < :start OR o.timestamp > :end)"
            f" AND NOT EXISTS (SELECT 1 FROM {RAW_MESSAGE_TABLE} n"
            " WHERE n.file_hash = :new AND n.mesg_num = o.mesg_num"
            " AND n.timestamp = o.timestamp))",
            {"old": old_hash, "new": new_hash, "start": start, "end": end},
        )
        return cursor.rowcount

    def _retire(self, table, file_hash, archive):
        if archive and self._holds(table, file_hash):
            self._archive(table, "file_hash = ?", (file_hash,))
        cursor = self.conn.execute(f'DELETE FROM "{table}" WHERE file_hash = ?', (file_hash,))
        return cursor.rowcount

    def _archive(self, table, where, params=()):
        archive = ARCHIVE_PREFIX + table.lstrip("_")
        columns = {
            row["name"]: row["type"]
            for row in self.conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        }
        self.conn.execute(
            f'CREATE TABLE IF NOT EXISTS "{archive}" AS SELECT * FROM "{table}" WHERE 0'
        )
        self._column_cache.pop(archive, None)
        archived = self.table_columns(archive)
        for name, sqltype in columns.items():
            if name not in archived:
                self.conn.execute(f'ALTER TABLE "{archive}" ADD COLUMN "{name}" {sqltype}')
        self._column_cache.pop(archive, None)
        names = ", ".join(f'"{name}"' for name in columns)
        self.conn.execute(
            f'INSERT INTO "{archive}" ({names}) SELECT {names} FROM "{table}" WHERE {where}',
            params,
        )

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
        unknown_message_count=None,
        undecoded=None,
    ):
        self.conn.execute(
            """INSERT OR REPLACE INTO _import_log
            (file_hash, file_path, file_id, file_dir, file_size, message_count, status,
             error_message, unknown_message_count, undecoded, grafit_version,
             fitparse_version, schema_fingerprint)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                (SELECT value FROM _schema_meta WHERE key = 'schema_fingerprint'))""",
            (
                file_hash,
                file_path,
                file_id,
                file_dir,
                file_size,
                message_count,
                status,
                error_message,
                unknown_message_count,
                undecoded,
                package_version("grafit"),
                package_version("python-fitparse"),
            ),
        )

    def note_failed_reimport(self, file_hash, message):
        self.conn.execute(
            "UPDATE _import_log SET last_error = ?,"
            " last_error_at = strftime('%Y-%m-%dT%H:%M:%S','now')"
            f" WHERE file_hash = ? AND status IN {_IMPORTED}",
            (message, file_hash),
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
            self.conn.execute(f"DELETE FROM {RAW_MESSAGE_TABLE} WHERE file_hash = ?", (file_hash,))
            self.refresh_tz_offsets()
        return count

    # A sample before its file's first full timestamp has no anchor, so no grafit can
    # resolve it; only samples after one are left over from an older decode.
    def monitoring_files_missing_timestamp(self):
        cursor = self.conn.execute(
            "SELECT DISTINCT m.file_hash FROM monitoring m"
            " WHERE m.timestamp IS NULL AND m.timestamp_16 IS NOT NULL"
            " AND EXISTS (SELECT 1 FROM monitoring a WHERE a.file_hash = m.file_hash"
            " AND a.timestamp IS NOT NULL AND a.id < m.id)"
        )
        return {row[0] for row in cursor.fetchall()}

    def files_with_relative_times(self):
        selects = [
            f'SELECT file_hash FROM "{table}" WHERE "{column}" < {MIN_ABSOLUTE_TIMESTAMP}'
            for table, columns in date_time_columns().items()
            for column in columns
            if column in self.table_columns(table)
        ]
        if not selects:
            return set()
        cursor = self.conn.execute(" UNION ".join(selects))
        return {row[0] for row in cursor.fetchall()}

    def stale_imports(self):
        logged = self.conn.execute(
            f"SELECT file_hash, undecoded FROM _import_log WHERE status IN {_IMPORTED}"
        ).fetchall()
        stale = defaultdict(set)
        for row in logged:
            if row["undecoded"] is None:
                stale[row["file_hash"]].add("unrecorded")
            elif newly_documented(json.loads(row["undecoded"])):
                stale[row["file_hash"]].add("profile")
        imported = {row["file_hash"] for row in logged}
        detected = {
            "monitoring": self.monitoring_files_missing_timestamp(),
            "clock": self.files_with_relative_times(),
        }
        for reason, hashes in detected.items():
            for fhash in hashes & imported:
                stale[fhash].add(reason)
        return dict(stale)

    def import_locations(self):
        cursor = self.conn.execute(
            f"SELECT file_hash, file_path, file_dir FROM _import_log WHERE status IN {_IMPORTED}"
        )
        return {row["file_hash"]: (row["file_path"], row["file_dir"]) for row in cursor}

    def raw_message_stats(self):
        cursor = self.conn.execute(
            f"SELECT mesg_num, COUNT(*) AS messages, COUNT(DISTINCT file_hash) AS files"
            f" FROM {RAW_MESSAGE_TABLE} GROUP BY mesg_num ORDER BY messages DESC, mesg_num"
        )
        return [tuple(row) for row in cursor.fetchall()]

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

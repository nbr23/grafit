import ast
import json
import logging
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import contextmanager
from fnmatch import fnmatchcase
from itertools import groupby

try:
    import fcntl
except ImportError:
    fcntl = None

from fitparse.profile import MESSAGE_TYPES

from grafit import package_version
from grafit.decode import decode_extra, encode_array, reference_fields, reference_raw
from grafit.schema import (
    EXTRA_COLUMN,
    MIN_ABSOLUTE_TIMESTAMP,
    RESERVED_COLUMNS,
    TZ_OFFSET_REFRESH_SQL,
    TZ_OFFSET_SOURCES,
    all_table_column_specs,
    date_time_columns,
    enum_columns,
    enum_value_maps,
    field_identities,
    generate_table_schema,
    newly_documented,
    schema_fingerprint,
    schema_objects,
    string_columns,
    tracking_table_column_specs,
    view_objects,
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
_IMPORTED = "('success', 'partial')"
SCHEMA_VERSION = "2.0.0"
OVERFLOW_TABLE = "_field_overflow"
LEGACY_OVERFLOW_TABLE = "_legacy_field_overflow"
ARCHIVED_OVERFLOW_TABLE = ARCHIVE_PREFIX + "field_overflow"
_ARCHIVED_IMPORT_LOG = ARCHIVE_PREFIX + "import_log"
EXCLUDE_TABLE = "_import_exclude"
_UNKNOWN_FIELD = re.compile(r"unknown_(\d+)")
MESSAGE_TABLES = frozenset(mt.name for mt in MESSAGE_TYPES.values())
ENUM_VALUES_META = "enum_values"
FIELD_IDENTITY_META = "field_identity"
_LEGACY_ARRAY = "{col} LIKE '%,%' AND {col} NOT LIKE '[%'"
_LEGACY_ALL_NULL = (
    "field_value LIKE '%,%' AND replace(replace(field_value, 'None', ''), ',', '') = ''"
)


class NewerSchemaError(RuntimeError):
    pass


class RestoreError(RuntimeError):
    pass


def _version(text):
    return tuple(int(part) for part in text.split("."))


def _enum_rewrites(old, new):
    rewrites = {}
    for raw in old.keys() | new.keys():
        before, after = old.get(raw, int(raw)), new.get(raw, int(raw))
        if before != after:
            rewrites[before] = after
    return rewrites


def _column_renames(old_fields, new_fields):
    targets = defaultdict(set)
    for key, old in old_fields.items():
        if old[0] is not None and key in new_fields:
            targets[old[0]].add(new_fields[key][0])
    return {
        old: next(iter(new))
        for old, new in targets.items()
        if len(new) == 1 and None not in new and old not in new
    }


def _followed_columns(old_fields, new_fields, moved):
    old_owners = Counter(old[0] for old in old_fields.values())
    new_owners = Counter(new[0] for new in new_fields.values())
    for key, new in new_fields.items():
        old = old_fields.get(key)
        if old is None or new[0] is None or old[0] is None:
            continue
        if old_owners[old[0]] != 1 or new_owners[new[0]] != 1:
            continue
        if old[0] == new[0] or moved.get(old[0]) == new[0]:
            yield new[0], old, new


def _decoding(scale, offset):
    return (scale or 1, offset or 0)


# Mirrors fitparse's _apply_scale_offset: scale divides only when truthy, offset subtracts after.
def _rescaler(old, new, is_float):
    old_scale, old_offset = _decoding(*old)
    new_scale, new_offset = new

    def decode(value):
        if not isinstance(value, (int, float)):
            return value
        raw = (value + old_offset) * old_scale
        if not is_float:
            raw = round(raw)
        if new_scale:
            raw = float(raw) / new_scale
        if new_offset:
            raw -= new_offset
        return raw

    def rescale(value):
        if isinstance(value, str) and value.startswith("["):
            return encode_array([decode(e) for e in json.loads(value)])
        return decode(value)

    return rescale


def _enum_type(identity, maps):
    _, type_name, scale, offset, _ = identity
    if scale is None and offset is None and type_name in maps:
        return type_name
    return None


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


def _reject_constant(constant):
    raise ValueError(constant)


def _legacy_extra_value(text, is_string):
    if text is None or is_string:
        return text
    try:
        return json.loads(text, parse_constant=_reject_constant)
    except ValueError:
        pass
    if text[:2] in ("b'", 'b"'):
        try:
            value = ast.literal_eval(text)
        except (ValueError, SyntaxError):
            return text
        if isinstance(value, bytes):
            return list(value)
    return text


def _legacy_extra_entry(row, strings):
    name, value = row["field_name"], row["field_value"]
    if row["field_type"] == "devfield":
        return f"dev:{name}", [_legacy_extra_value(value, False), row["field_units"]]
    unknown = _UNKNOWN_FIELD.fullmatch(name)
    if unknown:
        return unknown.group(1), _legacy_extra_value(value, False)
    return name, _legacy_extra_value(value, name in strings)


# Fields of one message are stored in definition order, so a repeated name always starts
# the next message. Consecutive messages can still merge into one group, so groups only pair
# with rows when there are exactly as many of each.
def _split_messages(rows):
    messages, seen = [], set()
    for row in rows:
        if not messages or row["field_name"] in seen:
            messages.append([])
            seen = set()
        messages[-1].append(row)
        seen.add(row["field_name"])
    return messages


# Component expansion needs the file's other fields and accumulators that run in file order,
# so only a re-import can decode a field with components.
def _promotable(mt, def_num, identities):
    field = mt.fields[def_num]
    if any(f.components for f in (field, *(field.subfields or ()))):
        return False
    owners = Counter(f[0] for f in identities[str(mt.mesg_num)]["fields"].values())
    for f in (field, *(field.subfields or ())):
        column = f.name.lower()
        if column not in RESERVED_COLUMNS and owners[column] > 1:
            logger.warning("Not promoting %s.%s: the column is shared", mt.name, column)
            return False
    return True


def _decodable(mesg_num):
    mt = MESSAGE_TYPES.get(mesg_num)
    return mt is not None and not any(
        f.components for field in mt.fields.values() for f in (field, *(field.subfields or ()))
    )


def _invalid(raw):
    return raw is None or (isinstance(raw, list) and all(e is None for e in raw))


# Developer fields were stored without their field_description, so only a re-import can name
# them; a row holding one stays raw.
def _decode_raw_fields(mt, fields, columns):
    if not all(key.isdigit() for key in fields):
        return None
    raw = {int(key): value for key, (_, value) in fields.items()}
    refs = {def_num: value for def_num, value in raw.items() if value is not None}
    values, extra, undocumented = {}, {}, set()
    for def_num, value in raw.items():
        field = mt.fields.get(def_num)
        if field is None:
            if not _invalid(value):
                extra[str(def_num)] = value
                undocumented.add(def_num)
            continue
        decoded = decode_extra(mt.name, field, value, refs)
        if decoded is None:
            continue
        name, val, is_column = decoded
        if is_column and name in columns:
            values[name] = val
        else:
            extra[name] = val
    return values, extra, undocumented


def _without_decoded(undecoded, mesg_num, kept, def_nums):
    if not kept and mesg_num in undecoded.get("messages", ()):
        undecoded["messages"] = [m for m in undecoded["messages"] if m != mesg_num]
    if def_nums:
        fields = undecoded.setdefault("fields", {})
        fields[str(mesg_num)] = sorted(set(fields.get(str(mesg_num), ())) | def_nums)
        undecoded["fields"] = {key: fields[key] for key in sorted(fields, key=int)}
    return undecoded


def _chunks(items, size=500):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _reference_values(row, extra, refs):
    values = {}
    for def_num, ref in refs.items():
        if str(def_num) in extra:
            raw = extra[str(def_num)]
        else:
            raw = reference_raw(ref, row.get(ref.name.lower()))
        if raw is not None:
            values[def_num] = raw
    return values


def _archive_name(table):
    if table == LEGACY_OVERFLOW_TABLE:
        return ARCHIVED_OVERFLOW_TABLE
    return ARCHIVE_PREFIX + table.lstrip("_")


def _first_serial(file_id_table, log_alias):
    return (
        f'(SELECT f.serial_number FROM "{file_id_table}" f'
        f" WHERE f.import_id = {log_alias}.id ORDER BY f.id LIMIT 1)"
    )


# Rows logged before source_path existed only have the path as given, so a glob over the
# root-relative path also matches it anywhere below a directory.
def _logged_path_matches(row, pattern):
    if row["source_path"] is not None:
        return fnmatchcase(row["source_path"], pattern)
    return fnmatchcase(row["file_path"], pattern) or fnmatchcase(row["file_path"], f"*/{pattern}")


def _live_name(archive):
    if archive == ARCHIVED_OVERFLOW_TABLE:
        return LEGACY_OVERFLOW_TABLE
    name = archive.removeprefix(ARCHIVE_PREFIX)
    return f"_{name}" if f"_{name}" in (RAW_MESSAGE_TABLE, "_import_log") else name


def _rekeyed_ddl(table, columns, archived, extra):
    defs = []
    for name, sqltype in columns:
        if name == "id":
            defs.append("id INTEGER" if archived else "id INTEGER PRIMARY KEY AUTOINCREMENT")
        elif name == "file_hash":
            defs.append("import_id INTEGER NOT NULL")
        else:
            defs.append(f'"{name}" {sqltype}'.rstrip())
    if extra:
        defs.append(f"{EXTRA_COLUMN} TEXT")
    return f'CREATE TABLE "{table}" ({", ".join(defs)})'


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

    # A schema major bump marks a database older code would damage, so it must not write to
    # one; minor and patch bumps stay compatible.
    def check_schema_version(self):
        if not self.table_columns("_schema_meta"):
            return
        stored = self._get_meta("schema_version")
        if stored is not None and _version(stored)[0] > _version(SCHEMA_VERSION)[0]:
            raise NewerSchemaError(
                f"{self.path} was written by a newer grafit (schema {stored}, this grafit"
                f" writes {SCHEMA_VERSION}): upgrade grafit"
            )

    def init_schema(self):
        self.check_schema_version()
        self._drop_older_grafit_leftovers()
        migrated = self._rekey_legacy() if self._legacy_tables() else None
        self._add_missing_columns(tracking_table_column_specs())
        identities = field_identities()
        followed = self._follow_profile_identity(identities)
        added = self.reconcile_columns()
        self.conn.executescript(generate_table_schema())
        self._column_cache.clear()
        self._sync_views()
        self.refresh_tz_offsets()
        previous = self._get_meta("schema_fingerprint")
        current = schema_fingerprint()
        if migrated is not None:
            logger.info(
                "Migrated %d table(s) to integer file keys; folded %d overflow value(s) into"
                " their rows, %d left in %s (run grafit import --reimport-stale)",
                migrated["tables"],
                migrated["folded"],
                migrated["left"],
                LEGACY_OVERFLOW_TABLE,
            )
        elif previous is not None and previous != current and added:
            logger.warning(
                "Schema changed since last run (fitparse upgrade?). Added %d column(s) "
                "across %d table(s). Values kept in _extra are promoted; other existing rows"
                " are NULL for new columns — run grafit import --reimport-stale to backfill"
                " the files that hold them.",
                len(added),
                len({t for t, _ in added}),
            )
        if followed and any(followed.values()):
            logger.info(
                "Followed the FIT profile: renamed %d table(s) and %d column(s), rescaled %d"
                " and re-typed %d column(s)",
                followed["tables"],
                followed["columns"],
                followed["rescaled"],
                followed["retyped"],
            )
        self._refresh_enum_values()
        decoded, messages = self._decode_documented_messages()
        if decoded:
            logger.info(
                "Decoded %d message(s) of %d newly documented type(s) out of %s",
                decoded,
                messages,
                RAW_MESSAGE_TABLE,
            )
        promoted, fields = self._promote_documented_fields(identities)
        if promoted:
            logger.info(
                "Promoted %d value(s) of %d newly documented field(s) out of %s",
                promoted,
                fields,
                EXTRA_COLUMN,
            )
        stored_identities = json.dumps(identities, sort_keys=True)
        if self._get_meta(FIELD_IDENTITY_META) != stored_identities:
            self._set_meta(FIELD_IDENTITY_META, stored_identities)
        if self._get_meta("array_encoding") != "json":
            converted = self._migrate_array_encoding()
            if converted:
                logger.info("Converted %d array value(s) to JSON", converted)
            self._set_meta("array_encoding", "json")
        stored = self._get_meta("schema_version")
        if stored is None or _version(stored) < _version(SCHEMA_VERSION):
            self._set_meta("schema_version", SCHEMA_VERSION)
        self._set_meta("schema_fingerprint", current)
        self.conn.commit()
        if migrated is not None:
            logger.info("Compacting the database after the migration...")
            self.conn.execute("VACUUM")
        return added

    def _legacy_tables(self):
        names = self.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        return [
            name
            for (name,) in names.fetchall()
            if name not in ("_import_log", _ARCHIVED_IMPORT_LOG)
            and "file_hash" in self.table_columns(name)
            and "import_id" not in self.table_columns(name)
        ]

    # A file_hash-era grafit run against a migrated database re-adds an empty file_hash
    # column to the tables whose DDL it writes by hand and recreates an empty
    # _field_overflow, then fails on its first file_hash index before writing any row.
    def _drop_older_grafit_leftovers(self):
        if "import_id" not in self.table_columns("record"):
            return
        names = self.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        dropped = []
        with self.transaction():
            for (table,) in names.fetchall():
                columns = self.table_columns(table)
                stray_column = "import_id" in columns
                if (
                    "file_hash" not in columns
                    or not (stray_column or table == OVERFLOW_TABLE)
                    or self.conn.execute(
                        f'SELECT 1 FROM "{table}" WHERE file_hash IS NOT NULL LIMIT 1'
                    ).fetchone()
                ):
                    continue
                indexes = self.conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                    " AND tbl_name = ? AND sql LIKE '%file_hash%'",
                    (table,),
                )
                for (index,) in indexes.fetchall():
                    self.conn.execute(f'DROP INDEX "{index}"')
                if stray_column:
                    self.conn.execute(f'ALTER TABLE "{table}" DROP COLUMN file_hash')
                else:
                    self.conn.execute(f'DROP TABLE "{table}"')
                self._column_cache.pop(table, None)
                dropped.append(table)
        if dropped:
            logger.warning(
                "Removed empty file_hash leftovers of an older grafit from %s",
                ", ".join(dropped),
            )

    def _rekey_legacy(self):
        created, indexes = schema_objects()
        with self.transaction():
            for table in ("_import_log", "_schema_meta"):
                if not self.table_columns(table):
                    self.conn.execute(created[table])
                    self._column_cache.pop(table, None)
            if self._get_meta("array_encoding") != "json":
                self._migrate_array_encoding()
                self._set_meta("array_encoding", "json")
            self._drop_views()
            # The array pass can create the overflow archive, so list the tables after it.
            self._column_cache.clear()
            tables = self._legacy_tables()
            self._map_file_hashes(tables)
            for table in tables:
                self._rekey_table(table, created.get(table), indexes.get(table, ()))
            folded = self._fold_legacy_overflow(OVERFLOW_TABLE, "")
            folded += self._fold_legacy_overflow(ARCHIVED_OVERFLOW_TABLE, ARCHIVE_PREFIX)
            left = self._keep_legacy_overflow()
            self.conn.execute("DROP TABLE temp._hash_key")
        self._column_cache.clear()
        return {"tables": len(tables), "folded": folded, "left": left}

    def _map_file_hashes(self, tables):
        self.conn.execute(
            "CREATE TEMP TABLE _hash_key"
            " (file_hash TEXT PRIMARY KEY, live_id INTEGER, archived_id INTEGER)"
        )
        self.conn.execute(
            "INSERT INTO _hash_key (file_hash, live_id) SELECT file_hash, id FROM _import_log"
        )
        if self.table_columns(_ARCHIVED_IMPORT_LOG):
            self.conn.execute(
                "INSERT INTO _hash_key (file_hash, archived_id)"
                f" SELECT file_hash, MAX(id) FROM {_ARCHIVED_IMPORT_LOG} WHERE true GROUP BY file_hash"
                " ON CONFLICT(file_hash) DO UPDATE SET archived_id = excluded.archived_id"
            )
        for table in tables:
            orphans = self.conn.execute(
                f'SELECT DISTINCT file_hash FROM "{table}" t'
                " WHERE NOT EXISTS (SELECT 1 FROM _hash_key k WHERE k.file_hash IS t.file_hash)"
            ).fetchall()
            for (file_hash,) in orphans:
                self._log_orphan(file_hash)

    # Rows whose file has no log row anywhere, NULL hash included, get an archived stub, so
    # they keep a key and stay out of the views as before.
    def _log_orphan(self, file_hash):
        stub = self.conn.execute(
            "INSERT INTO _import_log (file_hash, file_path, file_id, file_dir, status)"
            " VALUES (?, '', '', '', 'orphaned') RETURNING id",
            ("" if file_hash is None else file_hash,),
        ).fetchone()[0]
        self._archive("_import_log", "id = ?", (stub,))
        self.conn.execute("DELETE FROM _import_log WHERE id = ?", (stub,))
        self.conn.execute(
            "INSERT INTO _hash_key (file_hash, archived_id) VALUES (?, ?)", (file_hash, stub)
        )

    def _rekey_table(self, table, create_sql, index_sql):
        archived = table.startswith(ARCHIVE_PREFIX)
        columns = [
            (row["name"], row["type"])
            for row in self.conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        ]
        sequence = self.conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)
        ).fetchone()
        legacy = f"{table}__file_hash"
        self.conn.execute(f'ALTER TABLE "{table}" RENAME TO "{legacy}"')
        if create_sql is None:
            base = table[len(ARCHIVE_PREFIX) :] if archived else None
            create_sql = _rekeyed_ddl(table, columns, archived, base in MESSAGE_TABLES)
        self.conn.execute(create_sql)
        self._column_cache.pop(table, None)
        present = self.table_columns(table)
        for name, sqltype in columns:
            if name != "file_hash" and name not in present:
                self.conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {sqltype}')
        self._column_cache.pop(table, None)
        names = [f'"{name}"' for name, _ in columns if name != "file_hash"]
        key = "k.archived_id, k.live_id" if archived else "k.live_id, k.archived_id"
        copied = self.conn.execute(
            f'INSERT INTO "{table}" (import_id, {", ".join(names)})'
            f' SELECT COALESCE({key}), {", ".join("o." + n for n in names)}'
            f' FROM "{legacy}" o JOIN _hash_key k ON k.file_hash IS o.file_hash'
        ).rowcount
        expected = self.conn.execute(f'SELECT COUNT(*) FROM "{legacy}"').fetchone()[0]
        if copied != expected:
            raise RuntimeError(f"Rekeying {table} copied {copied} of {expected} rows")
        self.conn.execute(f'DROP TABLE "{legacy}"')
        if sequence is not None:
            self.conn.execute(
                "UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = ?",
                (sequence[0], table),
            )
            self.conn.execute(
                "INSERT INTO sqlite_sequence (name, seq) SELECT ?, ?"
                " WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name = ?)",
                (table, sequence[0], table),
            )
        for sql in index_sql:
            self.conn.execute(sql)

    def _fold_legacy_overflow(self, source, prefix):
        if not self.table_columns(source):
            return 0
        self.conn.execute(
            f'CREATE INDEX "_fold_{source}" ON "{source}" (import_id, message_type, id)'
        )
        types = self.conn.execute(f'SELECT DISTINCT message_type FROM "{source}"').fetchall()
        lookups = []
        for (message_type,) in types:
            target = prefix + message_type
            if prefix and EXTRA_COLUMN in self.table_columns(target):
                key = (
                    "import_id, timestamp"
                    if "timestamp" in self.table_columns(target)
                    else "import_id"
                )
                self.conn.execute(f'CREATE INDEX "_fold_{target}_key" ON "{target}" ({key})')
                self.conn.execute(f'CREATE INDEX "_fold_{target}_id" ON "{target}" (id)')
                lookups += [f"_fold_{target}_key", f"_fold_{target}_id"]
        self.conn.execute("CREATE TEMP TABLE _folded (id INTEGER PRIMARY KEY)")
        strings = string_columns()
        rows = self.conn.execute(
            "SELECT id, import_id, message_type, timestamp, field_name, field_value,"
            f' field_units, field_type FROM "{source}" ORDER BY import_id, message_type, id'
        )
        folded = 0
        for (import_id, message_type), group in groupby(
            rows, key=lambda row: (row["import_id"], row["message_type"])
        ):
            target = prefix + message_type
            columns = self.table_columns(target)
            if EXTRA_COLUMN not in columns:
                continue
            pairs = self._attribute_overflow(target, columns, import_id, list(group))
            names = strings.get(message_type, set())
            updates = []
            for row_id, fields in pairs.items():
                extra = dict(_legacy_extra_entry(field, names) for field in fields)
                updates.append((json.dumps(extra, separators=(",", ":"), allow_nan=False), row_id))
                self.conn.executemany(
                    "INSERT OR IGNORE INTO _folded (id) VALUES (?)",
                    [(field["id"],) for field in fields],
                )
                folded += len(fields)
            self.conn.executemany(f'UPDATE "{target}" SET {EXTRA_COLUMN} = ? WHERE id = ?', updates)
        self.conn.execute(f'DELETE FROM "{source}" WHERE id IN (SELECT id FROM temp._folded)')
        self.conn.execute("DROP TABLE temp._folded")
        for index in [f"_fold_{source}", *lookups]:
            self.conn.execute(f'DROP INDEX "{index}"')
        return folded

    def _attribute_overflow(self, target, columns, import_id, rows):
        timed = "timestamp" in columns
        candidates = defaultdict(list)
        stored = self.conn.execute(
            f'SELECT id, {"timestamp" if timed else "NULL"} FROM "{target}"'
            " WHERE import_id = ? ORDER BY id",
            (import_id,),
        )
        for row_id, timestamp in stored:
            candidates[timestamp].append(row_id)
        buckets = defaultdict(list)
        for row in rows:
            buckets[row["timestamp"] if timed else None].append(row)
        pairs = {}
        for timestamp, bucket in buckets.items():
            messages = _split_messages(bucket)
            ids = candidates.get(timestamp, ())
            if len(messages) == len(ids):
                pairs.update(zip(ids, messages))
        return pairs

    def _keep_legacy_overflow(self):
        if not self.table_columns(OVERFLOW_TABLE):
            return 0
        left = self.conn.execute(f"SELECT COUNT(*) FROM {OVERFLOW_TABLE}").fetchone()[0]
        if left:
            self.conn.execute(f"ALTER TABLE {OVERFLOW_TABLE} RENAME TO {LEGACY_OVERFLOW_TABLE}")
            self.conn.execute(
                f"CREATE INDEX idx_{LEGACY_OVERFLOW_TABLE}_import_id"
                f" ON {LEGACY_OVERFLOW_TABLE} (import_id)"
            )
        else:
            self.conn.execute(f"DROP TABLE {OVERFLOW_TABLE}")
        return left

    # Grafana reads while imports run: an unchanged view is left alone, and the changed ones
    # are swapped in one transaction, so a reader never sees one missing.
    def _sync_views(self):
        stored = dict(
            self.conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'view'").fetchall()
        )
        changed = [(name, sql) for name, sql in view_objects() if stored.get(name) != sql]
        if not changed:
            return 0
        with self.transaction():
            for name, sql in changed:
                self.conn.execute(f'DROP VIEW IF EXISTS "{name}"')
                self.conn.execute(sql)
        return len(changed)

    def _drop_views(self):
        views = self.conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'")
        for (view,) in views.fetchall():
            self.conn.execute(f'DROP VIEW "{view}"')

    # Runs before reconcile_columns, which would otherwise add each new name as an empty column.
    def _follow_profile_identity(self, current):
        if not self.table_columns("_schema_meta"):
            return None
        stored = self._get_meta(FIELD_IDENTITY_META)
        if stored is None:
            return None
        previous = json.loads(stored)
        if previous == current:
            return None
        stored_maps = self._get_meta(ENUM_VALUES_META)
        maps = (json.loads(stored_maps), enum_value_maps()) if stored_maps is not None else None
        pairs = [(previous[num], new) for num, new in current.items() if num in previous]
        table_renames = {
            old["table"]: new["table"] for old, new in pairs if old["table"] != new["table"]
        }
        column_renames = {
            new["table"]: _column_renames(old["fields"], new["fields"]) for old, new in pairs
        }
        counts = Counter(dict.fromkeys(("tables", "columns", "rescaled", "retyped"), 0))
        with self.transaction():
            if table_renames or any(column_renames.values()):
                self._drop_views()
            blocked = set()
            for old, new in table_renames.items():
                renamed = self._rename_table(old, new)
                if not renamed and self.table_columns(old):
                    blocked.add(new)
                    continue
                self._rename_table(ARCHIVE_PREFIX + old, ARCHIVE_PREFIX + new)
                counts["tables"] += renamed
            for old, new in pairs:
                if new["table"] in blocked:
                    continue
                renames = column_renames[new["table"]]
                self._follow_columns(ARCHIVE_PREFIX + new["table"], renames, old, new, maps)
                counts.update(self._follow_columns(new["table"], renames, old, new, maps))
        self._column_cache.clear()
        return counts

    def _rename_table(self, source, target):
        if not self.table_columns(source):
            return False
        if self.table_columns(target):
            logger.warning("Not renaming table %s to %s: it already exists", source, target)
            return False
        indexes = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ?"
            " AND sql IS NOT NULL",
            (source,),
        )
        for (index,) in indexes.fetchall():
            self.conn.execute(f'DROP INDEX "{index}"')
        self.conn.execute(f'ALTER TABLE "{source}" RENAME TO "{target}"')
        self._column_cache.pop(source, None)
        self._column_cache.pop(target, None)
        return True

    def _follow_columns(self, table, renames, old, new, maps):
        moved = self._rename_columns(table, renames)
        counts = self._convert_columns(table, old["fields"], new["fields"], moved, maps)
        counts["columns"] = len(moved)
        return counts

    def _rename_columns(self, table, renames):
        actual = self.table_columns(table)
        moves = {old: new for old, new in renames.items() if old in actual}
        while True:
            targets = Counter(moves.values())
            blocked = [
                (old, new)
                for old, new in moves.items()
                if targets[new] > 1 or (new in actual and new not in moves)
            ]
            if not blocked:
                break
            for old, new in blocked:
                logger.warning("Not renaming %s.%s to %s: it already exists", table, old, new)
                del moves[old]
        # Through temporary names, so two columns that swap names don't collide.
        for step, old in enumerate(moves):
            self.conn.execute(f'ALTER TABLE "{table}" RENAME COLUMN "{old}" TO "_renaming_{step}"')
        for step, new in enumerate(moves.values()):
            self.conn.execute(f'ALTER TABLE "{table}" RENAME COLUMN "_renaming_{step}" TO "{new}"')
        self._column_cache.pop(table, None)
        return moves

    def _convert_columns(self, table, old_fields, new_fields, moved, maps):
        columns = self.table_columns(table)
        counts = Counter()
        for column, old, new in _followed_columns(old_fields, new_fields, moved):
            if column not in columns:
                continue
            if _decoding(*old[2:4]) != _decoding(*new[2:4]):
                self._rescale_column(table, column, _rescaler(old[2:4], new[2:4], new[4]))
                counts["rescaled"] += 1
            if maps is None:
                continue
            stored, current = maps
            old_type, new_type = _enum_type(old, stored), _enum_type(new, current)
            if old_type != new_type:
                rewrites = _enum_rewrites(stored.get(old_type, {}), stored.get(new_type, {}))
                if rewrites:
                    self._rewrite_enum_column(table, column, rewrites)
                    counts["retyped"] += 1
        return counts

    def _rescale_column(self, table, column, rescale):
        self.conn.create_function("grafit_rescale", 1, rescale, deterministic=True)
        q = f'"{column}"'
        self.conn.execute(f'UPDATE "{table}" SET {q} = grafit_rescale({q}) WHERE {q} IS NOT NULL')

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

    def _promote_documented_fields(self, identities):
        candidates = self._promotion_candidates(identities)
        if not candidates:
            return 0, 0
        by_message = defaultdict(list)
        for mesg_num, def_num in sorted(candidates):
            by_message[mesg_num].append(MESSAGE_TYPES[mesg_num].fields[def_num])
        promoted = Counter()
        remaining = defaultdict(set)
        with self.transaction():
            for mesg_num, fields in by_message.items():
                mt = MESSAGE_TYPES[mesg_num]
                for table in (mt.name, ARCHIVE_PREFIX + mt.name):
                    if EXTRA_COLUMN in self.table_columns(table):
                        promoted.update(self._promote_fields(table, mt, fields, remaining))
            self._prune_undecoded(candidates, remaining)
        return sum(promoted.values()), len(promoted)

    def _promotion_candidates(self, identities):
        documented = set()
        for log in ("_import_log", _ARCHIVED_IMPORT_LOG):
            if "undecoded" not in self.table_columns(log):
                continue
            rows = self.conn.execute(f'SELECT undecoded FROM "{log}" WHERE undecoded IS NOT NULL')
            for (undecoded,) in rows.fetchall():
                for mesg_num, def_nums in json.loads(undecoded).get("fields", {}).items():
                    documented.update((int(mesg_num), def_num) for def_num in def_nums)
        stored = self._get_meta(FIELD_IDENTITY_META)
        if stored is not None:
            previous = json.loads(stored)
            for mesg_num, message in identities.items():
                known = previous.get(mesg_num, {}).get("fields")
                if known is None:
                    continue
                documented.update(
                    (int(mesg_num), int(key))
                    for key in message["fields"].keys() - known.keys()
                    if key.isdigit()
                )
        return {
            (mesg_num, def_num)
            for mesg_num, def_num in documented
            if mesg_num in MESSAGE_TYPES
            and def_num in MESSAGE_TYPES[mesg_num].fields
            and _promotable(MESSAGE_TYPES[mesg_num], def_num, identities)
        }

    def _promote_fields(self, table, mt, fields, remaining):
        refs = {field.def_num: reference_fields(mt, field) for field in fields}
        columns = self.table_columns(table)
        selected = "".join(
            f', "{name}"'
            for name in sorted({ref.name.lower() for r in refs.values() for ref in r.values()})
            if name in columns
        )
        where = " OR ".join(f"json_type({EXTRA_COLUMN}, ?) IS NOT NULL" for _ in fields)
        rows = self.conn.execute(
            f'SELECT id, import_id, {EXTRA_COLUMN}{selected} FROM "{table}" WHERE {where}',
            [f'$."{field.def_num}"' for field in fields],
        ).fetchall()
        promoted = Counter()
        updates = defaultdict(list)
        for row in map(dict, rows):
            stored = json.loads(row[EXTRA_COLUMN])
            extra, values = dict(stored), {}
            for field in fields:
                key = str(field.def_num)
                if key not in stored:
                    continue
                try:
                    ref_values = _reference_values(row, stored, refs[field.def_num])
                except ValueError:
                    remaining[(mt.mesg_num, field.def_num)].add(row["import_id"])
                    continue
                decoded = decode_extra(mt.name, field, extra.pop(key), ref_values)
                promoted[(mt.mesg_num, field.def_num)] += 1
                if decoded is None:
                    continue
                name, value, is_column = decoded
                if is_column:
                    values[name] = value
                else:
                    extra[name] = value
            if extra == stored and not values:
                continue
            encoded = json.dumps(extra, separators=(",", ":"), allow_nan=False) if extra else None
            targets = tuple(sorted(values))
            updates[targets].append((*(values[c] for c in targets), encoded, row["id"]))
        for targets, params in updates.items():
            for column in targets:
                self._ensure_column(table, mt.name, column)
            assignments = "".join(f'"{column}" = ?, ' for column in targets)
            self.conn.executemany(
                f'UPDATE "{table}" SET {assignments}{EXTRA_COLUMN} = ? WHERE id = ?', params
            )
        return promoted

    def _ensure_column(self, table, source, column):
        if column in self.table_columns(table):
            return
        declared = {
            row["name"]: row["type"]
            for row in self.conn.execute(f'PRAGMA table_info("{source}")').fetchall()
        }
        self.conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {declared[column]}')
        self._column_cache.pop(table, None)

    def _prune_undecoded(self, promoted, remaining):
        for log in ("_import_log", _ARCHIVED_IMPORT_LOG):
            if "undecoded" not in self.table_columns(log):
                continue
            rows = self.conn.execute(
                f'SELECT id, undecoded FROM "{log}" WHERE undecoded IS NOT NULL'
            ).fetchall()
            params = []
            for row in rows:
                undecoded = json.loads(row["undecoded"])
                fields = undecoded.get("fields", {})
                pruned = {}
                for mesg_num, def_nums in fields.items():
                    kept = [
                        d
                        for d in def_nums
                        if (int(mesg_num), d) not in promoted
                        or row["id"] in remaining[(int(mesg_num), d)]
                    ]
                    if kept:
                        pruned[mesg_num] = kept
                if pruned != fields:
                    undecoded["fields"] = pruned
                    params.append((json.dumps(undecoded, separators=(",", ":")), row["id"]))
            self.conn.executemany(f'UPDATE "{log}" SET undecoded = ? WHERE id = ?', params)

    def _decode_documented_messages(self):
        sources = [
            table
            for table in (RAW_MESSAGE_TABLE, _archive_name(RAW_MESSAGE_TABLE))
            if self.table_columns(table)
        ]
        documented = sorted(
            {
                mesg_num
                for source in sources
                for (mesg_num,) in self.conn.execute(
                    f'SELECT DISTINCT mesg_num FROM "{source}"'
                ).fetchall()
                if _decodable(mesg_num) and self.table_columns(MESSAGE_TYPES[mesg_num].name)
            }
        )
        if not documented:
            return 0, 0
        decoded = {}
        with self.transaction():
            for mesg_num in documented:
                decoded[mesg_num] = self._decode_raw_messages(MESSAGE_TYPES[mesg_num], sources)
            if any(MESSAGE_TYPES[m].name in TZ_OFFSET_SOURCES for m, n in decoded.items() if n):
                self.refresh_tz_offsets()
        return sum(decoded.values()), sum(1 for n in decoded.values() if n)

    # Rows are inserted in their raw id order so a file's rows keep their order and their id
    # run, and archived rows take ids from the live table's sequence, which restore keeps.
    def _decode_raw_messages(self, mt, sources):
        rows = sorted(
            (
                {**dict(row), "source": source}
                for source in sources
                for row in self.conn.execute(
                    f'SELECT id, import_id, timestamp, fields FROM "{source}" WHERE mesg_num = ?',
                    (mt.mesg_num,),
                ).fetchall()
            ),
            key=lambda row: row["id"],
        )
        columns = self.table_columns(mt.name)
        moved, archived = defaultdict(list), []
        counts, undocumented, kept = Counter(), defaultdict(set), set()
        for row in rows:
            decoded = _decode_raw_fields(mt, json.loads(row["fields"]), columns)
            if decoded is None:
                kept.add(row["import_id"])
                continue
            values, extra, unknown = decoded
            values["import_id"] = row["import_id"]
            if "timestamp" in columns:
                values["timestamp"] = row["timestamp"]
            values[EXTRA_COLUMN] = (
                json.dumps(extra, separators=(",", ":"), allow_nan=False) if extra else None
            )
            names = ", ".join(f'"{name}"' for name in values)
            placeholders = ", ".join("?" for _ in values)
            new_id = self.conn.execute(
                f'INSERT INTO "{mt.name}" ({names}) VALUES ({placeholders})', list(values.values())
            ).lastrowid
            moved[row["source"]].append(row["id"])
            if row["source"] != RAW_MESSAGE_TABLE:
                archived.append(new_id)
            counts[row["import_id"]] += 1
            undocumented[row["import_id"]] |= unknown
        for chunk in _chunks(archived):
            where = f"id IN ({', '.join('?' for _ in chunk)})"
            self._archive(mt.name, where, chunk)
            self.conn.execute(f'DELETE FROM "{mt.name}" WHERE {where}', chunk)
        for source, ids in moved.items():
            for chunk in _chunks(ids):
                self.conn.execute(
                    f'DELETE FROM "{source}" WHERE id IN ({", ".join("?" for _ in chunk)})', chunk
                )
        self._record_decoded_messages(mt.mesg_num, counts, undocumented, kept)
        return sum(counts.values())

    def _record_decoded_messages(self, mesg_num, counts, undocumented, kept):
        for log in ("_import_log", _ARCHIVED_IMPORT_LOG):
            if "undecoded" not in self.table_columns(log):
                continue
            self.conn.executemany(
                f'UPDATE "{log}" SET message_count = message_count + ?,'
                " unknown_message_count = MAX(unknown_message_count - ?, 0) WHERE id = ?",
                [(n, n, import_id) for import_id, n in counts.items()],
            )
            rows = self.conn.execute(
                f'SELECT id, undecoded FROM "{log}" WHERE undecoded IS NOT NULL'
            ).fetchall()
            params = []
            for row in rows:
                before = json.loads(row["undecoded"])
                after = _without_decoded(
                    json.loads(row["undecoded"]),
                    mesg_num,
                    row["id"] in kept,
                    undocumented.get(row["id"], set()),
                )
                if after != before:
                    params.append((json.dumps(after, separators=(",", ":")), row["id"]))
            self.conn.executemany(f'UPDATE "{log}" SET undecoded = ? WHERE id = ?', params)

    def _migrate_array_encoding(self):
        strings = string_columns()
        converted = 0
        for mt in MESSAGE_TYPES.values():
            skip = RESERVED_COLUMNS | {EXTRA_COLUMN} | strings.get(mt.name, set())
            for table in (mt.name, ARCHIVE_PREFIX + mt.name):
                columns = sorted(self.table_columns(table) - skip)
                if columns:
                    converted += self._migrate_table_arrays(table, columns)
        if self.table_columns(OVERFLOW_TABLE):
            converted += self._migrate_overflow_arrays(OVERFLOW_TABLE, strings, archive=True)
        if self.table_columns(ARCHIVED_OVERFLOW_TABLE):
            converted += self._migrate_overflow_arrays(
                ARCHIVED_OVERFLOW_TABLE, strings, archive=False
            )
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

    def is_archived(self, file_hash):
        if not self.table_columns(_ARCHIVED_IMPORT_LOG):
            return False
        cursor = self.conn.execute(
            f"SELECT 1 FROM {_ARCHIVED_IMPORT_LOG} WHERE file_hash = ?", (file_hash,)
        )
        return cursor.fetchone() is not None

    # Called after the new version's rows are in. Ties and files without timestamps count
    # as newer, so a rewritten state file like Lctns.fit still replaces its predecessor.
    def is_older_copy(self, import_id, previous):
        latest = self._timestamp_bound(import_id, "MAX")
        live = [self._timestamp_bound(old_id, "MAX") for old_id in previous]
        live = [ts for ts in live if ts is not None]
        return latest is not None and bool(live) and latest < max(live)

    def archive_outdated(self, import_id):
        self.conn.execute("UPDATE _import_log SET status = 'outdated' WHERE id = ?", (import_id,))
        archived = 0
        for table in [*self._tables_holding(import_id), RAW_MESSAGE_TABLE]:
            archived += self._retire(table, import_id, archive=True)
        self._retire("_import_log", import_id, archive=True, key="id")
        return archived

    def exclude(self, kind, pattern):
        cursor = self.conn.execute(
            f"INSERT OR IGNORE INTO {EXCLUDE_TABLE} (kind, pattern) VALUES (?, ?)", (kind, pattern)
        )
        self.conn.commit()
        return cursor.rowcount == 1

    def include(self, kind, pattern):
        cursor = self.conn.execute(
            f"DELETE FROM {EXCLUDE_TABLE} WHERE kind = ? AND pattern = ?", (kind, pattern)
        )
        self.conn.commit()
        return cursor.rowcount == 1

    def exclusions(self):
        if not self.table_columns(EXCLUDE_TABLE):
            return []
        cursor = self.conn.execute(
            f"SELECT kind, pattern, added_at FROM {EXCLUDE_TABLE} ORDER BY kind, pattern"
        )
        return [tuple(row) for row in cursor.fetchall()]

    def is_excluded(self, source_path=None, file_hash=None):
        return any(
            (kind == "path" and source_path is not None and fnmatchcase(source_path, pattern))
            or (kind == "hash" and pattern == file_hash)
            for kind, pattern, _ in self.exclusions()
        )

    def imports_matching(self, pattern):
        cursor = self.conn.execute(
            "SELECT file_hash, source_path, file_path FROM _import_log"
            f" WHERE status IN {_IMPORTED} ORDER BY id"
        )
        return [row["file_hash"] for row in cursor.fetchall() if _logged_path_matches(row, pattern)]

    def is_logged(self, file_hash):
        cursor = self.conn.execute("SELECT 1 FROM _import_log WHERE file_hash = ?", (file_hash,))
        return cursor.fetchone() is not None

    # A path matches when either is the other's tail, so the same file imported from the
    # GARMIN root, one of its directories or another mount point is one file, and rows
    # logged before source_path existed match on the path they were stored under. The
    # serial check keeps two watches' Location/Lctns.fit apart when only the tail is known.
    def previous_imports(self, source_path, file_hash, serial_number=None):
        cursor = self.conn.execute(
            "WITH known AS (SELECT il.id, il.file_hash,"
            " COALESCE(il.source_path, il.file_path) AS path,"
            f" {_first_serial('file_id', 'il')} AS serial"
            " FROM _import_log il)"
            " SELECT id FROM known WHERE file_hash != :hash"
            " AND (path = :path"
            " OR substr(path, -length(:path) - 1) = '/' || :path"
            " OR substr(:path, -length(path) - 1) = '/' || path)"
            " AND (:serial IS NULL OR serial IS NULL OR serial = :serial)"
            " ORDER BY id DESC",
            {"hash": file_hash, "path": source_path, "serial": serial_number},
        )
        return [row["id"] for row in cursor.fetchall()]

    # Same-hash rows wait under the negated key while the file's new rows go in; weather
    # stays put so it survives a re-import.
    def set_aside(self, import_id):
        staged = -import_id
        for table in [*self._tables_holding(import_id), RAW_MESSAGE_TABLE]:
            if table != "weather_hourly":
                self.conn.execute(
                    f'UPDATE "{table}" SET import_id = ? WHERE import_id = ?', (staged, import_id)
                )
        if self.table_columns(LEGACY_OVERFLOW_TABLE):
            self.conn.execute(
                f"DELETE FROM {LEGACY_OVERFLOW_TABLE} WHERE import_id = ?", (import_id,)
            )
        return staged

    def supersede(self, old_id, new_id, archive=True, partial=False):
        # Only rows older than everything in the new version stay live: history rotated
        # off the front of the file. A row that merely changed inside the new version's
        # span (a session whose end time moved) would otherwise live on as a duplicate.
        start = self._earliest_timestamp(new_id)
        # A truncated new version ends early, so what the old one has past its cut is kept too.
        end = self._timestamp_bound(new_id, "MAX") if partial else None
        folded = self._fold_raw(old_id, new_id, start, end)
        retired = 0
        for table in self._tables_holding(old_id):
            if "timestamp" in self.table_columns(table):
                folded += self._fold(table, old_id, new_id, start, end)
            retired += self._retire(table, old_id, archive)
        retired += self._retire(RAW_MESSAGE_TABLE, old_id, archive)
        retired += self._retire(LEGACY_OVERFLOW_TABLE, old_id, archive)
        self._retire("_import_log", old_id, archive, key="id")
        return folded, retired

    def supersede_stale_imports(self):
        folded = retired = 0
        with self.transaction():
            stale = self.conn.execute(
                f"WITH v AS (SELECT il.*, {_first_serial('file_id', 'il')} AS serial"
                " FROM _import_log il)"
                " SELECT old.id AS old_id, latest.id AS new_id, latest.status AS new_status"
                " FROM v old JOIN v latest"
                " ON latest.file_path = old.file_path AND latest.id > old.id"
                " WHERE latest.id = (SELECT MAX(c.id) FROM v c"
                f" WHERE c.file_path = old.file_path AND c.status IN {_IMPORTED}"
                " AND (old.serial IS NULL OR c.serial IS NULL OR c.serial = old.serial))"
                " ORDER BY old.file_path, old.id DESC"
            ).fetchall()
            for row in stale:
                row_folded, row_retired = self.supersede(
                    row["old_id"], row["new_id"], partial=row["new_status"] == "partial"
                )
                folded += row_folded
                retired += row_retired
            if stale:
                self.refresh_tz_offsets()
        return len(stale), folded, retired

    def _holds(self, table, import_id, key="import_id"):
        cursor = self.conn.execute(f'SELECT 1 FROM "{table}" WHERE {key} = ? LIMIT 1', (import_id,))
        return cursor.fetchone() is not None

    def _tables_holding(self, import_id):
        return [
            table
            for table in self._get_all_data_tables()
            if "import_id" in self.table_columns(table) and self._holds(table, import_id)
        ]

    def _earliest_timestamp(self, import_id):
        return self._timestamp_bound(import_id, "MIN")

    def _timestamp_bound(self, import_id, aggregate):
        bounds = [
            self.conn.execute(
                f'SELECT {aggregate}(timestamp) FROM "{table}" WHERE import_id = ?', (import_id,)
            ).fetchone()[0]
            for table in [*self._tables_holding(import_id), RAW_MESSAGE_TABLE]
            if "timestamp" in self.table_columns(table)
        ]
        pick = min if aggregate == "MIN" else max
        return pick((ts for ts in bounds if ts is not None), default=None)

    # `id IN (...)` evaluates the whole set before any row is re-keyed, so a folded row
    # can't hide another old row that shares its timestamp.
    def _fold(self, table, old_id, new_id, start, end):
        cursor = self.conn.execute(
            f'UPDATE "{table}" SET import_id = :new WHERE id IN ('
            f'SELECT o.id FROM "{table}" o'
            " WHERE o.import_id = :old AND o.timestamp IS NOT NULL"
            " AND (:start IS NULL OR o.timestamp < :start OR o.timestamp > :end)"
            f' AND NOT EXISTS (SELECT 1 FROM "{table}" n'
            " WHERE n.import_id = :new AND n.timestamp = o.timestamp))",
            {"old": old_id, "new": new_id, "start": start, "end": end},
        )
        return cursor.rowcount

    def _fold_raw(self, old_id, new_id, start, end):
        cursor = self.conn.execute(
            f"UPDATE {RAW_MESSAGE_TABLE} SET import_id = :new WHERE id IN ("
            f"SELECT o.id FROM {RAW_MESSAGE_TABLE} o"
            " WHERE o.import_id = :old AND o.timestamp IS NOT NULL"
            " AND (:start IS NULL OR o.timestamp < :start OR o.timestamp > :end)"
            f" AND NOT EXISTS (SELECT 1 FROM {RAW_MESSAGE_TABLE} n"
            " WHERE n.import_id = :new AND n.mesg_num = o.mesg_num"
            " AND n.timestamp = o.timestamp))",
            {"old": old_id, "new": new_id, "start": start, "end": end},
        )
        return cursor.rowcount

    def _retire(self, table, import_id, archive, key="import_id"):
        if not self.table_columns(table):
            return 0
        if archive and self._holds(table, import_id, key):
            self._archive(table, f"{key} = ?", (import_id,))
        cursor = self.conn.execute(f'DELETE FROM "{table}" WHERE {key} = ?', (import_id,))
        return cursor.rowcount

    def _archive(self, table, where, params=()):
        archive = _archive_name(table)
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

    def _archive_tables(self):
        cursor = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name LIKE ? ESCAPE '\\' AND name != ?",
            (ARCHIVE_PREFIX.replace("_", "\\_") + "%", _ARCHIVED_IMPORT_LOG),
        )
        return [row[0] for row in cursor.fetchall()]

    def _serial_of(self, import_id, table="file_id"):
        if not self.table_columns(table):
            return None
        row = self.conn.execute(
            f'SELECT serial_number FROM "{table}" WHERE import_id = ? ORDER BY id LIMIT 1',
            (import_id,),
        ).fetchone()
        return None if row is None else row[0]

    def archived_imports(self):
        if not self.table_columns(_ARCHIVED_IMPORT_LOG):
            return []
        rows, latest = Counter(), {}
        for table in self._archive_tables():
            if "import_id" not in self.table_columns(table):
                continue
            has_ts = "timestamp" in self.table_columns(table)
            cursor = self.conn.execute(
                f"SELECT import_id, COUNT(*), {'MAX(timestamp)' if has_ts else 'NULL'}"
                f' FROM "{table}" GROUP BY import_id'
            )
            for import_id, count, ts in cursor.fetchall():
                rows[import_id] += count
                if ts is not None:
                    latest[import_id] = max(ts, latest.get(import_id, ts))
        source = (
            "source_path" if "source_path" in self.table_columns(_ARCHIVED_IMPORT_LOG) else "NULL"
        )
        logged = self.conn.execute(
            f"SELECT id, file_hash, status, imported_at, COALESCE({source}, file_path) AS path"
            f" FROM {_ARCHIVED_IMPORT_LOG} ORDER BY id"
        ).fetchall()
        archived_file_id = _archive_name("file_id")
        return [
            {
                **dict(row),
                "rows": rows[row["id"]],
                "latest": latest.get(row["id"]),
                "live": self.previous_imports(
                    row["path"], row["file_hash"], self._serial_of(row["id"], archived_file_id)
                ),
            }
            for row in logged
        ]

    # The version comes back under its own key and then supersedes whatever is live at its
    # path, so the version it displaces is archived in turn and can be restored the same way.
    def restore_import(self, import_id):
        self.check_schema_version()
        with self.transaction():
            row = (
                self.conn.execute(
                    f"SELECT file_hash FROM {_ARCHIVED_IMPORT_LOG} WHERE id = ?", (import_id,)
                ).fetchone()
                if self.table_columns(_ARCHIVED_IMPORT_LOG)
                else None
            )
            if row is None:
                raise RestoreError(f"import {import_id} is not archived")
            live = self.conn.execute(
                "SELECT id FROM _import_log WHERE file_hash = ?", (row["file_hash"],)
            ).fetchone()
            if live is not None:
                raise RestoreError(
                    f"import {import_id} is the same file as live import {live['id']}"
                )
            result = self._restore(import_id)
            self.refresh_tz_offsets()
        return result

    def _restore(self, import_id):
        restored = sum(
            self._unarchive(table, import_id)
            for table in self._archive_tables()
            if "import_id" in self.table_columns(table)
        )
        self._unarchive(_ARCHIVED_IMPORT_LOG, import_id, key="id")
        self.conn.execute(
            "UPDATE _import_log SET status = 'success' WHERE id = ? AND status = 'outdated'",
            (import_id,),
        )
        row = self.conn.execute(
            "SELECT file_hash, COALESCE(source_path, file_path) AS path"
            " FROM _import_log WHERE id = ?",
            (import_id,),
        ).fetchone()
        displaced = self.previous_imports(row["path"], row["file_hash"], self._serial_of(import_id))
        archived = sum(self.supersede(old_id, import_id)[1] for old_id in displaced)
        return restored, displaced, archived

    def _versions(self):
        live = (
            "SELECT il.id, il.file_hash, il.file_path, il.status, 0 AS archived,"
            f" {_first_serial('file_id', 'il')} AS serial FROM _import_log il"
        )
        if not self.table_columns(_ARCHIVED_IMPORT_LOG):
            return live
        archived_file_id = _archive_name("file_id")
        serial = (
            _first_serial(archived_file_id, "al")
            if self.table_columns(archived_file_id)
            else "NULL"
        )
        return (
            f"{live} UNION ALL SELECT al.id, al.file_hash, al.file_path, al.status, 1,"
            f" {serial} FROM {_ARCHIVED_IMPORT_LOG} al"
        )

    def restore_cross_device_supersedes(self):
        if not self.table_columns(_ARCHIVED_IMPORT_LOG):
            return 0, 0
        reclaimed = 0
        with self.transaction():
            found = self.conn.execute(
                f"WITH v AS ({self._versions()})"
                " SELECT a.id, a.file_path, a.serial FROM v a"
                f" WHERE a.archived AND a.status IN {_IMPORTED} AND a.serial IS NOT NULL"
                " AND a.id = (SELECT MAX(w.id) FROM v w"
                " WHERE w.file_path = a.file_path AND w.serial = a.serial)"
                " AND EXISTS (SELECT 1 FROM v b WHERE NOT b.archived"
                " AND b.file_path = a.file_path AND b.serial != a.serial AND b.id > a.id)"
                " AND NOT EXISTS (SELECT 1 FROM _import_log l WHERE l.file_hash = a.file_hash)"
                " ORDER BY a.id"
            ).fetchall()
            for row in found:
                self._restore(row["id"])
                reclaimed += self._reclaim_folded(row["id"], row["file_path"], row["serial"])
            if found:
                self.refresh_tz_offsets()
        return len(found), reclaimed

    # A version that is its watch's only one at the path holds just its own insert, one
    # contiguous id run per table, plus the folded rows below it.
    def _reclaim_folded(self, owner, path, serial):
        holders = self.conn.execute(
            f"WITH v AS ({self._versions()})"
            " SELECT b.id, b.serial, (SELECT COUNT(*) FROM v o"
            " WHERE o.file_path = b.file_path AND o.serial = b.serial AND o.id != b.id) AS others"
            " FROM v b WHERE NOT b.archived AND b.file_path = ? AND b.serial != ?",
            (path, serial),
        ).fetchall()
        reclaimed = 0
        for holder in holders:
            if holder["others"]:
                logger.warning(
                    "Restored import %d at %s; rows it lost to import %d stay there, since"
                    " that watch has other versions of the file",
                    owner,
                    path,
                    holder["id"],
                )
                continue
            for table in [*self._tables_holding(holder["id"]), RAW_MESSAGE_TABLE]:
                if "timestamp" in self.table_columns(table):
                    reclaimed += self._reclaim_below_run(table, holder["id"], owner)
        return reclaimed

    def _reclaim_below_run(self, table, holder, owner):
        run_start, run_earliest = self.conn.execute(
            "WITH r AS (SELECT id, timestamp, id - ROW_NUMBER() OVER (ORDER BY id) AS grp"
            f' FROM "{table}" WHERE import_id = :holder)'
            " SELECT MIN(id), MIN(timestamp) FROM r WHERE grp = (SELECT MAX(grp) FROM r)",
            {"holder": holder},
        ).fetchone()
        if run_earliest is None:
            return 0
        below = {"holder": holder, "start": run_start, "earliest": run_earliest}
        mixed = self.conn.execute(
            f'SELECT 1 FROM "{table}" WHERE import_id = :holder AND id < :start'
            " AND (timestamp IS NULL OR timestamp >= :earliest) LIMIT 1",
            below,
        ).fetchone()
        if mixed is not None:
            return 0
        cursor = self.conn.execute(
            f'UPDATE "{table}" SET import_id = :owner WHERE import_id = :holder AND id < :start',
            {**below, "owner": owner},
        )
        return cursor.rowcount

    def _unarchive(self, archive, import_id, key="import_id"):
        table = _live_name(archive)
        if not self.table_columns(table) or not self._holds(archive, import_id, key):
            return 0
        columns = {
            row["name"]: row["type"]
            for row in self.conn.execute(f'PRAGMA table_info("{archive}")').fetchall()
        }
        for name, sqltype in columns.items():
            if name not in self.table_columns(table):
                self.conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {sqltype}')
        self._column_cache.pop(table, None)
        names = ", ".join(f'"{name}"' for name in columns)
        self.conn.execute(
            f'INSERT INTO "{table}" ({names}) SELECT {names} FROM "{archive}" WHERE {key} = ?',
            (import_id,),
        )
        return self.conn.execute(f'DELETE FROM "{archive}" WHERE {key} = ?', (import_id,)).rowcount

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
        source_path=None,
    ):
        return self.conn.execute(
            """INSERT INTO _import_log
            (file_hash, file_path, file_id, file_dir, file_size, message_count, status,
             error_message, unknown_message_count, undecoded, grafit_version,
             fitparse_version, source_path, schema_fingerprint)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                (SELECT value FROM _schema_meta WHERE key = 'schema_fingerprint'))
            ON CONFLICT(file_hash) DO UPDATE SET
                file_path = excluded.file_path,
                source_path = excluded.source_path,
                file_id = excluded.file_id,
                file_dir = excluded.file_dir,
                file_size = excluded.file_size,
                imported_at = strftime('%Y-%m-%dT%H:%M:%S','now'),
                message_count = excluded.message_count,
                status = excluded.status,
                error_message = excluded.error_message,
                unknown_message_count = excluded.unknown_message_count,
                last_error = NULL,
                last_error_at = NULL,
                grafit_version = excluded.grafit_version,
                fitparse_version = excluded.fitparse_version,
                schema_fingerprint = excluded.schema_fingerprint,
                undecoded = excluded.undecoded
            RETURNING id""",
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
                source_path,
            ),
        ).fetchone()[0]

    def note_failed_reimport(self, file_hash, message):
        self.conn.execute(
            "UPDATE _import_log SET last_error = ?,"
            " last_error_at = strftime('%Y-%m-%dT%H:%M:%S','now')"
            f" WHERE file_hash = ? AND status IN {_IMPORTED}",
            (message, file_hash),
        )

    # The log row stays, marked purged, so a re-import of the same file reuses its key and
    # finds the weather already fetched for it.
    def purge_file(self, file_hash):
        self.check_schema_version()
        row = self.conn.execute(
            "SELECT id FROM _import_log WHERE file_hash = ?", (file_hash,)
        ).fetchone()
        if row is None:
            return 0
        import_id = row["id"]
        count = 0
        with self.transaction():
            for table in [
                *self._tables_holding(import_id),
                RAW_MESSAGE_TABLE,
                LEGACY_OVERFLOW_TABLE,
            ]:
                if table != "weather_hourly" and self.table_columns(table):
                    cursor = self.conn.execute(
                        f'DELETE FROM "{table}" WHERE import_id = ?', (import_id,)
                    )
                    count += cursor.rowcount
            self.conn.execute("UPDATE _import_log SET status = 'purged' WHERE id = ?", (import_id,))
            self.refresh_tz_offsets()
        return count

    # A sample before its file's first full timestamp has no anchor, so no grafit can
    # resolve it; only samples after one are left over from an older decode.
    def monitoring_files_missing_timestamp(self):
        cursor = self.conn.execute(
            "SELECT DISTINCT m.import_id FROM monitoring m"
            " WHERE m.timestamp IS NULL AND m.timestamp_16 IS NOT NULL"
            " AND EXISTS (SELECT 1 FROM monitoring a WHERE a.import_id = m.import_id"
            " AND a.timestamp IS NOT NULL AND a.id < m.id)"
        )
        return {row[0] for row in cursor.fetchall()}

    def files_with_relative_times(self):
        selects = [
            f'SELECT import_id FROM "{table}" WHERE "{column}" < {MIN_ABSOLUTE_TIMESTAMP}'
            for table, columns in date_time_columns().items()
            for column in columns
            if column in self.table_columns(table)
        ]
        if not selects:
            return set()
        cursor = self.conn.execute(" UNION ".join(selects))
        return {row[0] for row in cursor.fetchall()}

    def files_with_legacy_overflow(self):
        if not self.table_columns(LEGACY_OVERFLOW_TABLE):
            return set()
        cursor = self.conn.execute(f"SELECT DISTINCT import_id FROM {LEGACY_OVERFLOW_TABLE}")
        return {row[0] for row in cursor.fetchall()}

    def stale_imports(self):
        logged = self.conn.execute(
            f"SELECT id, file_hash, undecoded FROM _import_log WHERE status IN {_IMPORTED}"
        ).fetchall()
        stale = defaultdict(set)
        for row in logged:
            if row["undecoded"] is None:
                stale[row["file_hash"]].add("unrecorded")
            elif newly_documented(json.loads(row["undecoded"])):
                stale[row["file_hash"]].add("profile")
        hashes = {row["id"]: row["file_hash"] for row in logged}
        detected = {
            "monitoring": self.monitoring_files_missing_timestamp(),
            "clock": self.files_with_relative_times(),
            "overflow": self.files_with_legacy_overflow(),
        }
        for reason, import_ids in detected.items():
            for import_id in import_ids & hashes.keys():
                stale[hashes[import_id]].add(reason)
        return dict(stale)

    def import_locations(self):
        cursor = self.conn.execute(
            f"SELECT file_hash, file_path, file_dir FROM _import_log WHERE status IN {_IMPORTED}"
        )
        return {row["file_hash"]: (row["file_path"], row["file_dir"]) for row in cursor}

    def raw_message_stats(self):
        cursor = self.conn.execute(
            f"SELECT mesg_num, COUNT(*) AS messages, COUNT(DISTINCT import_id) AS files"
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

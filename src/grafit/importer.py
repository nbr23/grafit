import hashlib
import json
import logging
import math
import re
from collections import defaultdict
from datetime import UTC, datetime, time
from pathlib import Path

import fitparse
from fitparse.processors import UTC_REFERENCE

from grafit import monitoring, plane_spotting
from grafit.db import RAW_MESSAGE_TABLE, encode_array
from grafit.models import BatchImportResult, ImportResult
from grafit.schema import (
    DATE_TIME_TYPES,
    MIN_ABSOLUTE_FIT_TIME,
    RESERVED_COLUMNS,
    SYSTEM_TIME_FIELDS,
    TZ_OFFSET_SOURCES,
)

logger = logging.getLogger(__name__)


def file_hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


_DATE_RE = re.compile(r"\b(19|20)(\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b")


def _generate_file_id(fit_path):
    dir_name = fit_path.parent.name
    stem = fit_path.stem
    m = _DATE_RE.search(stem)
    if m:
        date_str = m.group(1) + m.group(2) + m.group(3) + m.group(4)
        return f"{dir_name}_{stem}_{date_str}"
    return f"{dir_name}_{stem}"


def _convert_value(val):
    if val is None:
        return None
    if isinstance(val, datetime):
        if val.tzinfo is None:
            val = val.replace(tzinfo=UTC)
        return int(val.timestamp())
    if isinstance(val, time):
        return val.hour * 3600 + val.minute * 60 + val.second
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, (int, float, str)):
        return val
    if isinstance(val, bytes):
        return val
    if isinstance(val, tuple):
        return encode_array([_convert_value(v) for v in val])
    return str(val)


def import_file(db, fit_path, force=False, reimport=frozenset()):
    fit_path = Path(fit_path)
    if not fit_path.exists():
        return ImportResult(
            file_path=str(fit_path),
            file_hash="",
            status="error",
            error_message=f"File not found: {fit_path}",
        )

    try:
        fhash = file_hash(fit_path)
        size = fit_path.stat().st_size
    except OSError as e:
        return ImportResult(
            file_path=str(fit_path),
            file_hash="",
            status="error",
            error_message=_describe(e),
        )

    force = force or fhash in reimport
    if not force and db.is_imported(fhash):
        return ImportResult(
            file_path=str(fit_path),
            file_hash=fhash,
            status="skipped",
        )

    try:
        messages, is_plane_spotting, truncated = _decode(fit_path)
        batches, overflow_rows, tables_affected, msg_count, undecoded = _collect_rows(
            db, messages, fhash, is_plane_spotting
        )
        unknown_count = len(batches[RAW_MESSAGE_TABLE])
    except Exception as e:
        logger.debug("Failed to decode %s", fit_path, exc_info=True)
        return _record_failure(db, fit_path, fhash, "", size, _describe(e))

    file_id = _generate_file_id(fit_path)
    status = "success" if truncated is None else "partial"

    try:
        with db.transaction():
            if not force and db.is_imported(fhash):
                return ImportResult(
                    file_path=str(fit_path),
                    file_hash=fhash,
                    status="skipped",
                )
            previous = db.previous_imports(str(fit_path), fhash)
            reimport = db.is_logged(fhash)
            staged = db.set_aside(fhash) if reimport else None

            for table_name, rows in batches.items():
                _normalize_batch(rows)
                db.insert_rows(table_name, rows)

            if overflow_rows:
                db.insert_rows("_field_overflow", overflow_rows)

            kept = _supersede_previous(db, fhash, staged, previous, status == "partial")
            if kept:
                logger.info(
                    "Kept %d row(s) from earlier versions of %s that it no longer contains",
                    kept,
                    fit_path.name,
                )

            if staged or previous or batches.keys() & TZ_OFFSET_SOURCES:
                db.refresh_tz_offsets()

            db.log_import(
                fhash,
                str(fit_path),
                file_id,
                fit_path.parent.name,
                size,
                msg_count,
                status,
                truncated,
                unknown_message_count=unknown_count,
                undecoded=undecoded,
            )
    except Exception as e:  # noqa: BLE001
        logger.error("Failed to import %s: %s", fit_path.name, e)
        return _record_failure(db, fit_path, fhash, file_id, size, str(e))

    return ImportResult(
        file_path=str(fit_path),
        file_hash=fhash,
        file_id=file_id,
        status=status,
        error_message=truncated,
        message_count=msg_count,
        unknown_message_count=unknown_count,
        tables_affected=sorted(tables_affected),
    )


def _describe(error):
    if isinstance(error, fitparse.utils.FitParseError):
        return str(error)
    return f"{type(error).__name__}: {error}"


_CRC_SIZE = 2


def _decode(fit_path):
    is_plane_spotting = plane_spotting.is_plane_spotting_file(fit_path)
    fit = fitparse.FitFile(str(fit_path))
    if is_plane_spotting:
        plane_spotting.register_dev_fields(fit)
    messages = []
    try:
        for message in fit.get_messages():
            messages.append(message)  # noqa: PERF402
    except fitparse.utils.FitEOFError as e:
        if not _shorter_than_declared(fit_path):
            raise
        if messages and _cut_short(messages[-1]):
            messages.pop()
        if not messages:
            raise
        return messages, is_plane_spotting, _describe(e)
    return messages, is_plane_spotting, None


# A corrupted file of full length can also hit EOF, when a misparsed message reads past
# the end; only a file shorter than its header declares was cut off.
def _shorter_than_declared(fit_path):
    with open(fit_path, "rb") as f:
        header = f.read(8)
    if len(header) < 8:
        return False
    declared = header[0] + int.from_bytes(header[4:8], "little") + _CRC_SIZE
    return fit_path.stat().st_size < declared


# fitparse yields the message whose field reads hit EOF with only the fields read so far.
def _cut_short(message):
    defined = message.def_mesg.field_defs + message.def_mesg.dev_field_defs
    read = sum(1 for field_data in message.fields if field_data.field_def is not None)
    return read < len(defined)


def _collect_rows(db, messages, fhash, is_plane_spotting):
    batches = defaultdict(list)
    overflow_rows = []
    tables_affected = set()
    msg_count = 0
    timestamps = monitoring.Timestamp16()
    unknown_messages = set()
    unknown_fields = defaultdict(set)

    for seq, message in enumerate(messages):
        msg_name = message.name
        known_cols = db.table_columns(msg_name)
        if not known_cols:
            batches[RAW_MESSAGE_TABLE].append(_raw_row(message, fhash, seq))
            unknown_messages.add(message.mesg_num)
            continue

        row = {"file_hash": fhash}
        msg_count += 1

        msg_timestamp = None
        for field_data in message.fields:
            if field_data.name and field_data.name.lower() == "timestamp":
                if not _relative_time(msg_name, field_data):
                    msg_timestamp = _convert_value(field_data.value)
                break
        msg_timestamp = timestamps.resolve(message, msg_timestamp)
        if msg_timestamp is not None and "timestamp" in known_cols:
            row["timestamp"] = msg_timestamp

        dev_fallbacks = {}
        for field_data in monitoring.resolve_subfields(message):
            name = field_data.name.lower() if field_data.name else None
            if name is None:
                continue

            if is_plane_spotting and plane_spotting.is_sighting_dev_field(field_data):
                continue

            val = _convert_value(field_data.value)
            if val is None:
                continue

            if field_data.field is None and field_data.field_def is not None:
                unknown_fields[message.mesg_num].add(field_data.field_def.def_num)

            if _relative_time(msg_name, field_data):
                overflow_rows.append(
                    _overflow_row(
                        fhash, msg_name, msg_timestamp, name, field_data.raw_value, field_data
                    )
                )
            elif field_data.field_type == "devfield":
                overflow_rows.append(
                    _overflow_row(fhash, msg_name, msg_timestamp, name, val, field_data)
                )
                native = _native_column(message, field_data, known_cols)
                if native is not None:
                    dev_fallbacks.setdefault(native, val)
            elif name == "timestamp":
                continue
            elif name in known_cols and name not in RESERVED_COLUMNS:
                row[name] = val
            else:
                overflow_rows.append(
                    _overflow_row(fhash, msg_name, msg_timestamp, name, val, field_data)
                )

        for name, val in dev_fallbacks.items():
            row.setdefault(name, val)

        if is_plane_spotting and msg_name == "lap":
            sighting = plane_spotting.extract_sighting(message, fhash, msg_timestamp)
            if sighting is not None:
                batches["plane_sighting"].append(sighting)
                tables_affected.add("plane_sighting")

        batches[msg_name].append(row)
        tables_affected.add(msg_name)

    undecoded = _undecoded_summary(unknown_messages, unknown_fields)
    return batches, overflow_rows, tables_affected, msg_count, undecoded


def _undecoded_summary(unknown_messages, unknown_fields):
    return json.dumps(
        {
            "messages": sorted(unknown_messages),
            "fields": {str(m): sorted(unknown_fields[m]) for m in sorted(unknown_fields)},
        },
        separators=(",", ":"),
    )


def _overflow_row(fhash, msg_name, timestamp, name, val, field_data):
    return {
        "file_hash": fhash,
        "message_type": msg_name,
        "timestamp": timestamp,
        "field_name": name,
        "field_value": str(val) if not isinstance(val, str) else val,
        "field_units": field_data.units,
        "field_type": field_data.field_type,
    }


def _relative_time(msg_name, field_data):
    return (
        field_data.type.name in DATE_TIME_TYPES
        and isinstance(field_data.raw_value, int)
        and field_data.raw_value < MIN_ABSOLUTE_FIT_TIME
        and (msg_name, field_data.name) not in SYSTEM_TIME_FIELDS
    )


def _native_column(message, field_data, known_cols):
    native_num = getattr(field_data.field, "native_field_num", None)
    if native_num is None or message.mesg_type is None:
        return None
    native = message.mesg_type.fields.get(native_num)
    if native is None or native.name in RESERVED_COLUMNS or native.name not in known_cols:
        return None
    return native.name


_FIT_TIMESTAMP = 253


def _raw_row(message, fhash, seq):
    fields = {}
    timestamp = None
    for field_data in message.fields:
        field_def = field_data.field_def
        if field_def is None:
            if field_data.name == "timestamp" and not _relative_time(message.name, field_data):
                timestamp = _convert_value(field_data.value)
            continue
        fields[_raw_key(field_def)] = [field_def.base_type.name, _raw_json(field_data.raw_value)]
        if field_def.def_num == _FIT_TIMESTAMP and timestamp is None:
            timestamp = _raw_timestamp(field_data.raw_value)
    return {
        "file_hash": fhash,
        "mesg_num": message.mesg_num,
        "seq": seq,
        "timestamp": timestamp,
        "fields": json.dumps(fields, allow_nan=False),
    }


def _raw_key(field_def):
    dev_data_index = getattr(field_def, "dev_data_index", None)
    if dev_data_index is None:
        return str(field_def.def_num)
    return f"dev{dev_data_index}.{field_def.def_num}"


def _raw_json(value):
    if isinstance(value, (tuple, list)):
        return [_raw_json(v) for v in value]
    if isinstance(value, bytes):
        return list(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (int, float, str)):
        return value
    return str(value)


def _raw_timestamp(raw_value):
    if not isinstance(raw_value, int) or raw_value < MIN_ABSOLUTE_FIT_TIME:
        return None
    return raw_value + UTC_REFERENCE


def _record_failure(db, fit_path, fhash, file_id, size, message):
    try:
        if db.is_imported(fhash):
            db.note_failed_reimport(fhash, message)
        else:
            db.log_import(
                fhash,
                str(fit_path),
                file_id,
                fit_path.parent.name,
                size,
                0,
                "error",
                message,
            )
        db.conn.commit()
    except Exception:
        logger.debug("Could not log the failed import of %s", fit_path, exc_info=True)
    return ImportResult(
        file_path=str(fit_path),
        file_hash=fhash,
        file_id=file_id,
        status="error",
        error_message=message,
    )


# The staged rows came from this same file, which is still on disk, so what the new rows
# cover can be dropped rather than archived.
def _supersede_previous(db, fhash, staged, previous, partial):
    kept = 0
    if staged:
        kept += db.supersede(staged, fhash, archive=False, partial=partial)[0]
    for old_hash in previous:
        kept += db.supersede(old_hash, fhash, partial=partial)[0]
    return kept


def _normalize_batch(rows):
    all_keys = set()
    for row in rows:
        all_keys.update(row.keys())
    for row in rows:
        for key in all_keys:
            row.setdefault(key, None)


def _is_hidden(relative_path):
    return any(part.startswith(".") for part in relative_path.parts)


def import_directory(db, path, force=False, recursive=True, reimport=frozenset()):
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Path not found: {path}")

    if path.is_file():
        result = import_file(db, path, force, reimport)
        batch = BatchImportResult()
        batch.add(result)
        return batch

    pattern = "**/*.[fF][iI][tT]" if recursive else "*.[fF][iI][tT]"
    fit_files = sorted(path.glob(pattern), key=lambda p: p.name)

    batch = BatchImportResult()
    for fp in fit_files:
        if _is_hidden(fp.relative_to(path)):
            logger.debug("Skipping hidden %s", fp)
            continue
        if fp.suffix.lower() == ".fit":
            result = import_file(db, fp, force, reimport)
            batch.add(result)
            if result.status == "success":
                logger.info("Imported %s (%d messages)", fp.name, result.message_count)
            elif result.status == "partial":
                logger.warning(
                    "Imported %s partially (%d messages): %s",
                    fp.name,
                    result.message_count,
                    result.error_message,
                )
            elif result.failed:
                logger.warning("Failed %s: %s", fp.name, result.error_message)

    return batch

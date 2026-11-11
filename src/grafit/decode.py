import json
import math
from datetime import UTC, datetime, time

from fitparse.base import FitFileDecoder
from fitparse.processors import FitFileDataProcessor
from fitparse.records import FieldData

from grafit.schema import (
    DATE_TIME_TYPES,
    MIN_ABSOLUTE_FIT_TIME,
    RESERVED_COLUMNS,
    SYSTEM_TIME_FIELDS,
)

_PROCESSOR = FitFileDataProcessor()


def encode_array(elements):
    elements = [None if isinstance(e, float) and not math.isfinite(e) else e for e in elements]
    if all(e is None for e in elements):
        return None
    return json.dumps(elements, separators=(",", ":"), allow_nan=False, default=str)


def convert_value(val):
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
        return encode_array([convert_value(v) for v in val])
    return str(val)


def raw_json(value):
    if isinstance(value, (tuple, list)):
        return [raw_json(v) for v in value]
    if isinstance(value, bytes):
        return list(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (int, float, str)):
        return value
    return str(value)


def json_value(value):
    if isinstance(value, (tuple, list)):
        return [json_value(v) for v in value]
    return raw_json(convert_value(value))


def relative_time(msg_name, field_data):
    return (
        field_data.type.name in DATE_TIME_TYPES
        and isinstance(field_data.raw_value, int)
        and field_data.raw_value < MIN_ABSOLUTE_FIT_TIME
        and (msg_name, field_data.name) not in SYSTEM_TIME_FIELDS
    )


def _apply_scale_offset(field, value):
    if isinstance(value, tuple):
        return tuple(_apply_scale_offset(field, v) for v in value)
    if isinstance(value, (int, float)):
        if field.scale:
            value = float(value) / field.scale
        if field.offset:
            value = value - field.offset
    return value


def _stored_raw(value):
    if isinstance(value, list):
        return tuple(_stored_raw(v) for v in value)
    return value


def reference_raw(field, stored):
    if stored is None:
        return None
    if isinstance(stored, int):
        return stored
    if isinstance(stored, str) and stored.isdigit():
        return int(stored)
    for raw, label in (field.type.values or {}).items():
        if label == stored:
            return raw
    raise ValueError(stored)


def reference_fields(mesg_type, field):
    return {
        ref.def_num: mesg_type.fields[ref.def_num]
        for subfield in field.subfields or ()
        for ref in subfield.ref_fields
        if ref.def_num in mesg_type.fields
    }


def decode_extra(msg_name, field, stored, refs):
    raw = _stored_raw(stored)
    field, parent = FitFileDecoder._resolve_subfield(field, refs)
    value = _apply_scale_offset(field, field.render(raw))
    field_data = FieldData(field=field, parent_field=parent, value=value, raw_value=raw)
    _PROCESSOR.run_type_processor(field_data)
    _PROCESSOR.run_field_processor(field_data)
    _PROCESSOR.run_unit_processor(field_data)
    name = field_data.name.lower()
    if relative_time(msg_name, field_data):
        return name, raw, False
    val = convert_value(field_data.value)
    if val is None or name == "timestamp":
        return None
    if name in RESERVED_COLUMNS:
        return name, json_value(field_data.value), False
    return name, val, True

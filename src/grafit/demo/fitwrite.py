"""Minimal FIT encoder driven by the fitparse profile.

`FitWriter.add("record", timestamp=..., heart_rate=...)` looks each field up in
`fitparse.profile.MESSAGE_TYPES` and inverts fitparse's own decode, so no field
table is maintained here: whatever the profile can read, this can write.
"""

import struct
from datetime import datetime

from fitparse.base import BASE_TYPES
from fitparse.profile import MESSAGE_TYPES
from fitparse.records import Crc

FIT_EPOCH = 631065600  # 1989-12-31T00:00:00Z, the FIT date_time origin

_PROTOCOL_VERSION = 0x20
_PROFILE_VERSION = 2192
_MAX_LOCAL_TYPES = 16
_STRING = 0x07

_MESSAGES = {mt.name: (num, mt) for num, mt in MESSAGE_TYPES.items()}
_BASE_TYPE_IDS = {bt.name: ident for ident, bt in BASE_TYPES.items()}


class FieldSpec:
    __slots__ = ("def_num", "base_type", "scale", "offset", "enum_values")

    def __init__(self, def_num, field):
        self.def_num = def_num
        self.base_type = field.base_type.identifier
        self.scale = field.scale
        self.offset = field.offset
        values = getattr(field.type, "values", None)
        self.enum_values = {name: num for num, name in values.items()} if values else None


def _field_specs(message_name):
    _, message_type = _MESSAGES[message_name]
    specs = {}
    for def_num, field in message_type.fields.items():
        specs[field.name] = FieldSpec(def_num, field)
        for subfield in field.subfields or ():
            specs.setdefault(subfield.name, FieldSpec(def_num, subfield))
    return specs


_SPECS = {}


def _spec(message_name, field_name):
    if message_name not in _SPECS:
        _SPECS[message_name] = _field_specs(message_name)
    try:
        return _SPECS[message_name][field_name]
    except KeyError:
        raise KeyError(f"{message_name} has no field {field_name!r} in the FIT profile") from None


def _encode_string(value, size=None):
    raw = str(value).encode("utf-8")
    if size is None:
        return raw + b"\x00"
    return raw[: size - 1].ljust(size, b"\x00")


def _encode(base_type, value, *, scale=None, offset=None, enum_values=None, size=None):
    """Encode one field value to (bytes, byte_size). Lists become FIT arrays."""
    if isinstance(value, (list, tuple)):
        parts = [
            _encode(base_type, v, scale=scale, offset=offset, enum_values=enum_values)
            for v in value
        ]
        return b"".join(p for p, _ in parts), sum(s for _, s in parts)

    if base_type == _STRING:
        raw = _encode_string(value, size)
        return raw, len(raw)

    if isinstance(value, datetime):
        value = int(value.timestamp()) - FIT_EPOCH
    elif isinstance(value, str):
        if enum_values is None or value not in enum_values:
            raise ValueError(f"{value!r} is not a value of this FIT enum")
        value = enum_values[value]

    fmt = BASE_TYPES[base_type].fmt
    if fmt in ("f", "d"):
        value = float(value)
    else:
        if scale or offset:
            value = (value + (offset or 0)) * (scale or 1)
        value = int(round(value))

    return struct.pack("<" + fmt, value), struct.calcsize(fmt)


class FitWriter:
    def __init__(self):
        self._records = bytearray()
        self._local_types = {}
        self._signatures = {}

    def add(self, message_name, _raw=None, _dev=None, **values):
        """Append one data message; `None` values are omitted.

        `_raw`: {def_num: (base_type_name, value)} for fields the profile doesn't define.
        `_dev`: [(def_num, base_type_name, size, value)] developer fields, in order, with
        no field_description records — the shape a watch app produces.
        """
        fields = []
        for name, value in values.items():
            if value is None:
                continue
            spec = _spec(message_name, name)
            payload, size = _encode(
                spec.base_type,
                value,
                scale=spec.scale,
                offset=spec.offset,
                enum_values=spec.enum_values,
            )
            fields.append((spec.def_num, spec.base_type, size, payload))

        for def_num, (base_type_name, value) in (_raw or {}).items():
            base_type = _BASE_TYPE_IDS[base_type_name]
            payload, size = _encode(base_type, value)
            fields.append((def_num, base_type, size, payload))

        fields.sort(key=lambda f: f[0])

        dev_fields = []
        for def_num, base_type_name, size, value in _dev or ():
            base_type = _BASE_TYPE_IDS[base_type_name]
            payload, size = _encode(base_type, value, size=size)
            dev_fields.append((def_num, base_type, size, payload))

        local = self._definition(message_name, fields, dev_fields)

        self._records.append(local)
        for _def_num, _base_type, _size, payload in fields + dev_fields:
            self._records += payload

    def _definition(self, message_name, fields, dev_fields):
        """Emit a definition when this message's field set changes — that re-emission is
        what lets a message carry variable-length strings without declaring sizes up front."""
        local = self._local_types.get(message_name)
        if local is None:
            local = len(self._local_types)
            if local >= _MAX_LOCAL_TYPES:
                raise ValueError("more than 16 message types in one FIT file")
            self._local_types[message_name] = local

        signature = (
            tuple((f[0], f[1], f[2]) for f in fields),
            tuple((f[0], f[2]) for f in dev_fields),
        )
        if self._signatures.get(message_name) == signature:
            return local
        self._signatures[message_name] = signature

        global_num = _MESSAGES[message_name][0]
        header = 0x40 | (0x20 if dev_fields else 0x00) | local
        out = bytearray([header, 0x00, 0x00])
        out += struct.pack("<H", global_num)
        out.append(len(fields))
        for def_num, base_type, size, _payload in fields:
            out += bytes([def_num, size, base_type])
        if dev_fields:
            out.append(len(dev_fields))
            for def_num, _base_type, size, _payload in dev_fields:
                out += bytes([def_num, size, 0])  # dev_data_index 0
        self._records += out
        return local

    def build(self):
        header = (
            struct.pack("<BBHI", 12, _PROTOCOL_VERSION, _PROFILE_VERSION, len(self._records))
            + b".FIT"
        )
        body = header + bytes(self._records)
        return body + struct.pack("<H", Crc.calculate(body))

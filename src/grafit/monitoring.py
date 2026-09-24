from fitparse.processors import UTC_REFERENCE
from fitparse.records import FieldData

# respiration_rate and friends carry full timestamps that can run ahead of the
# monitoring stream; anchoring on them wraps a timestamp_16 sample ~18 h forward.
_ANCHORED_MESSAGES = frozenset({"monitoring", "monitoring_info"})


class Timestamp16:
    def __init__(self):
        self._anchor = None

    def resolve(self, message, timestamp):
        if message.name not in _ANCHORED_MESSAGES:
            return timestamp
        if timestamp is None:
            ts16 = message.get_value("timestamp_16")
            if ts16 is None or self._anchor is None:
                return None
            timestamp = self._anchor + ((ts16 - (self._anchor - UTC_REFERENCE)) & 0xFFFF)
        self._anchor = timestamp
        return timestamp


def _unresolved(field_data):
    return field_data.parent_field is None and getattr(field_data.field, "subfields", None)


def _scaled(field, raw_value):
    value = field.render(raw_value)
    if isinstance(value, (int, float)):
        if field.scale:
            value = float(value) / field.scale
        if field.offset:
            value = value - field.offset
    return value


def _resolve_subfield(field_data, raw_values):
    for subfield in field_data.field.subfields:
        if any(raw_values.get(ref.def_num) == ref.raw_value for ref in subfield.ref_fields):
            return FieldData(
                field_def=field_data.field_def,
                field=subfield,
                parent_field=field_data.field,
                value=_scaled(subfield, field_data.raw_value),
                raw_value=field_data.raw_value,
            )
    return field_data


# fitparse matches subfield references against the raw fields only, before expanding
# components, so monitoring `cycles` never becomes `steps`/`strokes` when its
# activity_type comes from current_activity_type_intensity. Redundant once fitparse
# resolves subfields after component expansion.
def resolve_subfields(message):
    fields = message.fields
    if not any(_unresolved(fd) for fd in fields):
        return fields
    raw_values = {fd.def_num: fd.raw_value for fd in fields if fd.field is not None}
    return [_resolve_subfield(fd, raw_values) if _unresolved(fd) else fd for fd in fields]

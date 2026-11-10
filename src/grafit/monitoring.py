from fitparse.processors import UTC_REFERENCE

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

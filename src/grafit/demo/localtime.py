from datetime import UTC
from zoneinfo import ZoneInfo

TIMEZONE = "America/Los_Angeles"

_ZONE = ZoneInfo(TIMEZONE)


def utc_offset(when):
    return int(when.astimezone(_ZONE).utcoffset().total_seconds())


def to_utc(local_naive):
    """Interpret a naive Los Angeles wall clock as an aware UTC datetime."""
    return local_naive.replace(tzinfo=_ZONE).astimezone(UTC)

"""Los Angeles local time, falling back to a fixed -08:00 with no tz database."""

from datetime import UTC, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

TIMEZONE = "America/Los_Angeles"
FALLBACK_UTC_OFFSET_S = -8 * 3600


def _zone():
    try:
        return ZoneInfo(TIMEZONE)
    except ZoneInfoNotFoundError:
        return None


_ZONE = _zone()


def utc_offset(when):
    if _ZONE is None:
        return FALLBACK_UTC_OFFSET_S
    return int(when.astimezone(_ZONE).utcoffset().total_seconds())


def to_utc(local_naive):
    """Interpret a naive Los Angeles wall clock as an aware UTC datetime."""
    if _ZONE is None:
        return local_naive.replace(tzinfo=UTC) - timedelta(seconds=FALLBACK_UTC_OFFSET_S)
    return local_naive.replace(tzinfo=_ZONE).astimezone(UTC)

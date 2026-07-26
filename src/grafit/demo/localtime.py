"""Los Angeles local time, falling back to a fixed -08:00 with no tz database."""

from datetime import timedelta, timezone

TIMEZONE = "America/Los_Angeles"
FALLBACK_UTC_OFFSET_S = -8 * 3600


def _zone():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(TIMEZONE)
    except Exception:  # no tz database in this environment
        return None


_ZONE = _zone()


def utc_offset(when):
    if _ZONE is None:
        return FALLBACK_UTC_OFFSET_S
    return int(when.astimezone(_ZONE).utcoffset().total_seconds())


def to_utc(local_naive):
    """Interpret a naive Los Angeles wall clock as an aware UTC datetime."""
    if _ZONE is None:
        return local_naive.replace(tzinfo=timezone.utc) - timedelta(seconds=FALLBACK_UTC_OFFSET_S)
    return local_naive.replace(tzinfo=_ZONE).astimezone(timezone.utc)

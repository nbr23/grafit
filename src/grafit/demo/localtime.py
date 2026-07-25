"""Los Angeles local time for the demo dataset: sleep and activity times are picked
as local wall clock and stored as UTC. Falls back to a fixed -08:00 where no tz
database is installed."""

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
    """Seconds to add to UTC to get Los Angeles local time at `when`."""
    if _ZONE is None:
        return FALLBACK_UTC_OFFSET_S
    return int(when.astimezone(_ZONE).utcoffset().total_seconds())


def to_utc(local_naive):
    """Interpret a naive Los Angeles wall clock as an aware UTC datetime."""
    if _ZONE is None:
        return local_naive.replace(tzinfo=timezone.utc) - timedelta(seconds=FALLBACK_UTC_OFFSET_S)
    return local_naive.replace(tzinfo=_ZONE).astimezone(timezone.utc)

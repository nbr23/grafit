import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime

logger = logging.getLogger(__name__)

API_URL = "https://archive-api.open-meteo.com/v1/archive"
WEATHER_VARIABLES = ("temperature_2m", "apparent_temperature", "relativehumidity_2m")
SEMICIRCLE_TO_DEGREE = 180.0 / (2**31)
RATE_LIMIT_RETRIES = 3
RATE_LIMIT_BACKOFF_SECONDS = 5
MAX_RETRY_AFTER_SECONDS = 60
MAX_SESSIONS_PER_RUN = 50
MAX_ATTEMPTS = 10
RETRY_BASE_SECONDS = 3600
MAX_RETRY_INTERVAL_SECONDS = 7 * 86400


class RateLimited(Exception):
    pass


class Unreachable(Exception):
    pass


def semicircles_to_degrees(semicircles):
    return semicircles * SEMICIRCLE_TO_DEGREE


def _parse_iso_utc(s):
    return int(datetime.fromisoformat(s).replace(tzinfo=UTC).timestamp())


def _utc_date(unix_ts):
    return datetime.fromtimestamp(unix_ts, tz=UTC).strftime("%Y-%m-%d")


def _retry_delay(error, attempt):
    retry_after = error.headers.get("Retry-After") if error.headers else None
    try:
        return min(int(retry_after), MAX_RETRY_AFTER_SECONDS)
    except (TypeError, ValueError):
        return RATE_LIMIT_BACKOFF_SECONDS * 2**attempt


def _get_json(url, timeout):
    for attempt in range(RATE_LIMIT_RETRIES + 1):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code != 429:
                raise
            if attempt == RATE_LIMIT_RETRIES:
                raise RateLimited(str(e)) from e
            time.sleep(_retry_delay(e, attempt))


def fetch_hourly(lat_deg, lon_deg, start_date, end_date, *, timeout=10):
    params = {
        "latitude": f"{lat_deg:.2f}",
        "longitude": f"{lon_deg:.2f}",
        "start_date": start_date,
        "end_date": end_date,
        "hourly": ",".join(WEATHER_VARIABLES),
        "timezone": "UTC",
    }
    payload = _get_json(f"{API_URL}?{urllib.parse.urlencode(params)}", timeout)

    hourly = payload.get("hourly") or {}
    times = hourly.get("time") or []
    temps = hourly.get("temperature_2m") or [None] * len(times)
    apparent = hourly.get("apparent_temperature") or [None] * len(times)
    humidity = hourly.get("relativehumidity_2m") or [None] * len(times)

    rows = []
    for i, iso in enumerate(times):
        rows.append(
            {
                "hour_timestamp": _parse_iso_utc(iso),
                "temperature_c": temps[i] if i < len(temps) else None,
                "apparent_temperature_c": apparent[i] if i < len(apparent) else None,
                "relativehumidity_pct": humidity[i] if i < len(humidity) else None,
            }
        )
    return rows


_UPSERT_SQL = """
INSERT INTO weather_hourly
    (import_id, hour_timestamp, temperature_c, apparent_temperature_c, relativehumidity_pct)
VALUES (:import_id, :hour_timestamp, :temperature_c, :apparent_temperature_c,
        :relativehumidity_pct)
ON CONFLICT(import_id, hour_timestamp) DO UPDATE SET
    temperature_c = excluded.temperature_c,
    apparent_temperature_c = excluded.apparent_temperature_c,
    relativehumidity_pct = excluded.relativehumidity_pct,
    fetched_at = excluded.fetched_at
"""

_READING_COLUMNS = ("temperature_c", "apparent_temperature_c", "relativehumidity_pct")


def fetch_for_session(
    db, import_id, label, start_lat_semi, start_lon_semi, start_unix_ts, end_unix_ts
):
    if start_lat_semi is None or start_lon_semi is None or start_unix_ts is None:
        return 0

    lat = semicircles_to_degrees(start_lat_semi)
    lon = semicircles_to_degrees(start_lon_semi)
    start_date = _utc_date(start_unix_ts)
    end_date = _utc_date(max(end_unix_ts - 1, start_unix_ts))

    try:
        readings = fetch_hourly(lat, lon, start_date, end_date)
    except urllib.error.HTTPError as e:
        logger.warning("Weather API HTTP %d for %s: %s", e.code, label, e.reason)
        return 0
    except (urllib.error.URLError, TimeoutError) as e:
        raise Unreachable(str(e)) from e
    except (json.JSONDecodeError, ValueError) as e:
        logger.warning("Weather fetch failed for %s: %s", label, e)
        return 0

    # The archive lags a few days and returns nulls for hours it doesn't have yet; storing
    # them would mark the session as covered and it would never be fetched again.
    rows = [
        {"import_id": import_id, **r}
        for r in readings
        if any(r[c] is not None for c in _READING_COLUMNS)
    ]
    if not rows:
        return 0

    try:
        with db.transaction():
            db.conn.executemany(_UPSERT_SQL, rows)
    except Exception as e:  # noqa: BLE001
        logger.warning("Weather insert failed for %s: %s", label, e)
        return 0
    logger.info("Weather: %d rows for %s", len(rows), label)
    return len(rows)


def sessions_missing_weather(db, *, force=False):
    """Sessions with coordinates and a start time whose span isn't fully covered by stored
    readings (all of them when `force`)."""
    sql = """
    WITH spans AS (
      SELECT s.import_id, il.file_id, s.start_position_lat, s.start_position_long,
             COALESCE(s.start_time, s.timestamp) AS ts,
             COALESCE(s.start_time, s.timestamp)
               + MAX(COALESCE(s.total_elapsed_time, 0), 1) AS end_ts
      FROM session s
      JOIN _import_log il ON il.id = s.import_id
      WHERE s.start_position_lat IS NOT NULL
        AND s.start_position_long IS NOT NULL
        AND COALESCE(s.start_time, s.timestamp) IS NOT NULL
    )
    SELECT * FROM spans
    """
    if not force:
        sql += """
    WHERE (SELECT COUNT(*) FROM weather_hourly wh
           WHERE wh.import_id = spans.import_id
             AND wh.hour_timestamp + 3600 > spans.ts
             AND wh.hour_timestamp < spans.end_ts
             AND COALESCE(wh.temperature_c, wh.apparent_temperature_c,
                          wh.relativehumidity_pct) IS NOT NULL)
        < CAST((spans.end_ts - 1) / 3600 AS INTEGER) - spans.ts / 3600 + 1
    """
    return db.conn.execute(sql).fetchall()


def _retry_interval(attempts):
    return min(RETRY_BASE_SECONDS * 2**attempts, MAX_RETRY_INTERVAL_SECONDS)


def _attempts(db):
    rows = db.conn.execute("SELECT import_id, attempts, last_attempt_at FROM _weather_attempt")
    return {row[0]: (row[1], row[2]) for row in rows.fetchall()}


def _record_attempt(db, import_id, now):
    db.conn.execute(
        "INSERT INTO _weather_attempt (import_id, attempts, last_attempt_at) VALUES (?, 1, ?)"
        " ON CONFLICT(import_id) DO UPDATE SET attempts = attempts + 1,"
        " last_attempt_at = excluded.last_attempt_at",
        (import_id, now),
    )
    db.conn.commit()


# The archive lags a few days, so a recent session is retried with a growing interval and
# given up on once MAX_ATTEMPTS answers still left hours missing; a periodic import would
# otherwise re-request every such session on every run.
def _due(db, sessions, force, limit, now):
    attempts = {} if force else _attempts(db)
    due, deferred, given_up = [], 0, 0
    for row in sessions:
        tried, last = attempts.get(row["import_id"], (0, None))
        if tried >= MAX_ATTEMPTS:
            given_up += 1
        elif last is not None and now < last + _retry_interval(tried):
            deferred += 1
        else:
            due.append((tried, row))
    due.sort(key=lambda entry: (entry[0], -entry[1]["ts"]))
    rows = [row for _, row in due]
    if limit:
        return rows[:limit], deferred, given_up, max(len(rows) - limit, 0)
    return rows, deferred, given_up, 0


def backfill(db, *, force=False, limit=MAX_SESSIONS_PER_RUN, now=None):
    now = int(time.time()) if now is None else now
    sessions = sessions_missing_weather(db, force=force)
    if not sessions:
        print("No sessions need weather data.")
        return 0, 0

    batch, deferred, given_up, over_cap = _due(db, sessions, force, limit, now)
    total = len(batch)
    if total:
        print(f"Fetching weather for {total} session(s)...")
    fetched = 0
    warnings = 0
    tried = set()
    for i, row in enumerate(batch, 1):
        label = row["file_id"]
        if force and row["import_id"] not in tried:
            db.conn.execute("DELETE FROM weather_hourly WHERE import_id = ?", (row["import_id"],))
            db.conn.execute("DELETE FROM _weather_attempt WHERE import_id = ?", (row["import_id"],))
            db.conn.commit()
        try:
            count = fetch_for_session(
                db,
                row["import_id"],
                label,
                row["start_position_lat"],
                row["start_position_long"],
                row["ts"],
                row["end_ts"],
            )
        except (RateLimited, Unreachable) as e:
            remaining = total - i + 1
            warnings += remaining
            reason = "rate limited" if isinstance(e, RateLimited) else f"unreachable ({e})"
            print(
                f"  [{i}/{total}] {label} {reason}; stopping, "
                f"{remaining} session(s) left for the next run"
            )
            break
        if row["import_id"] not in tried:
            _record_attempt(db, row["import_id"], now)
            tried.add(row["import_id"])
        if count > 0:
            fetched += 1
        else:
            warnings += 1
        print(f"  [{i}/{total}] {label} {'OK' if count > 0 else 'skipped'}")

    if total:
        print(f"Done: {fetched} fetched, {warnings} skipped/failed.")
    _report_held_back(deferred, given_up, over_cap, limit)
    return fetched, warnings


def _report_held_back(deferred, given_up, over_cap, limit):
    if deferred:
        print(f"Weather: {deferred} session(s) waiting to retry (the archive lags a few days)")
    if given_up:
        print(
            f"Weather: {given_up} session(s) given up after {MAX_ATTEMPTS} tries"
            " (grafit backfill-weather --force retries them)"
        )
    if over_cap:
        print(
            f"Weather: {over_cap} session(s) over the per-run cap of {limit}, left for the next run"
        )

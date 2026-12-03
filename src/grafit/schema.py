import hashlib
import json
import sqlite3

from fitparse.processors import UTC_REFERENCE
from fitparse.profile import FIELD_TYPES, MESSAGE_TYPES

BASE_TYPE_TO_SQLITE = {
    0x00: "TEXT",  # enum -> store resolved string
    0x01: "INTEGER",  # sint8
    0x02: "INTEGER",  # uint8
    0x83: "INTEGER",  # sint16
    0x84: "INTEGER",  # uint16
    0x85: "INTEGER",  # sint32
    0x86: "INTEGER",  # uint32
    0x07: "TEXT",  # string
    0x88: "REAL",  # float32
    0x89: "REAL",  # float64
    0x0A: "INTEGER",  # uint8z
    0x8B: "INTEGER",  # uint16z
    0x8C: "INTEGER",  # uint32z
    0x0D: "BLOB",  # byte
    0x8E: "INTEGER",  # sint64
    0x8F: "INTEGER",  # uint64
    0x90: "INTEGER",  # uint64z
}


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _get_base_type_id(field):
    t = field.type
    if hasattr(t, "identifier"):
        return t.identifier
    if hasattr(t, "base_type") and hasattr(t.base_type, "identifier"):
        return t.base_type.identifier
    return None


def _sqlite_type_for_field(field):
    if getattr(field, "scale", None) is not None:
        return "REAL"
    type_id = _get_base_type_id(field)
    if type_id is not None:
        return BASE_TYPE_TO_SQLITE.get(type_id, "TEXT")
    return "TEXT"


_STRING_BASE_TYPE = 0x07
_FLOAT_BASE_TYPES = frozenset({0x88, 0x89})
RESERVED_COLUMNS = frozenset({"id", "import_id", "timestamp"})
EXTRA_COLUMN = "_extra"

# fitparse's own threshold: smaller date_time values count seconds since power-on.
MIN_ABSOLUTE_FIT_TIME = 0x10000000
MIN_ABSOLUTE_TIMESTAMP = UTC_REFERENCE + MIN_ABSOLUTE_FIT_TIME
DATE_TIME_TYPES = frozenset({"date_time", "local_date_time"})
# The device side of a timestamp correlation is system time by definition, and the only
# thing that could later turn relative times into absolute ones.
SYSTEM_TIME_FIELDS = frozenset({("timestamp_correlation", "system_timestamp")})


def _collect_columns(message_type):
    seen = set()
    columns = []

    for field in message_type.fields.values():
        name = field.name.lower()
        if name in RESERVED_COLUMNS:
            continue
        if name not in seen:
            seen.add(name)
            columns.append((name, _sqlite_type_for_field(field)))

        if getattr(field, "subfields", None):
            for sf in field.subfields:
                sf_name = sf.name.lower()
                if sf_name not in seen and sf_name not in RESERVED_COLUMNS:
                    seen.add(sf_name)
                    columns.append((sf_name, _sqlite_type_for_field(sf)))

    return columns


def _has_timestamp(message_type):
    return any(f.name.lower() == "timestamp" for f in message_type.fields.values())


def generate_table_ddl(message_name, message_type):
    table = _quote(message_name)
    raw_name = message_name

    lines = [
        f"CREATE TABLE IF NOT EXISTS {table} (",
        "    id INTEGER PRIMARY KEY AUTOINCREMENT,",
        "    import_id INTEGER NOT NULL,",
    ]

    has_ts = _has_timestamp(message_type)
    if has_ts:
        lines.append("    timestamp INTEGER,")

    for col_name, col_type in _collect_columns(message_type):
        lines.append(f"    {_quote(col_name)} {col_type},")

    lines.append(f"    {EXTRA_COLUMN} TEXT")
    lines.append(");")

    stmts = ["\n".join(lines)]

    if has_ts:
        stmts.append(f"CREATE INDEX IF NOT EXISTS idx_{raw_name}_timestamp ON {table}(timestamp);")
        stmts.append(
            f"CREATE INDEX IF NOT EXISTS idx_{raw_name}_import_id_timestamp "
            f"ON {table}(import_id, timestamp);"
        )
    else:
        stmts.append(f"CREATE INDEX IF NOT EXISTS idx_{raw_name}_import_id ON {table}(import_id);")

    if raw_name == "session":
        stmts.append(f"CREATE INDEX IF NOT EXISTS idx_session_sport ON {table}(sport);")

    if raw_name == "stress_level":
        stmts.append(
            f"CREATE INDEX IF NOT EXISTS idx_stress_level_time ON {table}(stress_level_time);"
        )

    return "\n".join(stmts)


def generate_tracking_tables():
    return """CREATE TABLE IF NOT EXISTS _import_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_hash TEXT NOT NULL UNIQUE,
    file_path TEXT NOT NULL,
    file_id TEXT NOT NULL,
    file_dir TEXT NOT NULL,
    file_size INTEGER,
    imported_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S','now')),
    message_count INTEGER,
    status TEXT NOT NULL DEFAULT 'success',
    error_message TEXT,
    unknown_message_count INTEGER,
    last_error TEXT,
    last_error_at TEXT,
    grafit_version TEXT,
    fitparse_version TEXT,
    schema_fingerprint TEXT,
    undecoded TEXT,
    source_path TEXT
);
CREATE INDEX IF NOT EXISTS idx__import_log_file_path ON _import_log(file_path);
CREATE INDEX IF NOT EXISTS idx__import_log_source_path ON _import_log(source_path);

CREATE TABLE IF NOT EXISTS _schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S','now'))
);

CREATE TABLE IF NOT EXISTS _raw_message (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id INTEGER NOT NULL,
    mesg_num INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    timestamp INTEGER,
    fields TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx__raw_message_file ON _raw_message(import_id, mesg_num, timestamp);

CREATE TABLE IF NOT EXISTS _tz_offset (
    start_ts INTEGER PRIMARY KEY,
    offset_seconds INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS _weather_attempt (
    import_id INTEGER PRIMARY KEY,
    attempts INTEGER NOT NULL,
    last_attempt_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS _import_exclude (
    kind TEXT NOT NULL CHECK (kind IN ('hash', 'path')),
    pattern TEXT NOT NULL,
    added_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S','now')),
    PRIMARY KEY (kind, pattern)
);"""


# timestamp_correlation also pairs timestamp/local_timestamp, but Garmin's daily Device/
# files keep the pre-DST offset for days after each change.
TZ_OFFSET_SOURCES = ("monitoring_info", "activity", "skin_temp_overnight")
_BEFORE_ALL_TIME = -9223372036854775808
_AFTER_ALL_TIME = 9223372036854775807
_MAX_UTC_OFFSET_S = 14 * 3600


def _observed_offsets():
    return "\n  UNION\n  ".join(
        f"SELECT timestamp AS ts, "
        f"CAST(ROUND((local_timestamp - timestamp) / 900.0) * 900 AS INTEGER) AS offset_seconds "
        f"FROM {table} WHERE timestamp IS NOT NULL AND local_timestamp IS NOT NULL"
        for table in TZ_OFFSET_SOURCES
    )


TZ_OFFSET_REFRESH_SQL = f"""INSERT OR REPLACE INTO _tz_offset (start_ts, offset_seconds)
WITH observed AS (
  {_observed_offsets()}
),
neighbours AS (
  SELECT ts, offset_seconds,
    LAG(offset_seconds) OVER w AS previous,
    LEAD(offset_seconds) OVER w AS next
  FROM observed
  WHERE ABS(offset_seconds) <= {_MAX_UTC_OFFSET_S}
  WINDOW w AS (ORDER BY ts, offset_seconds)
),
corroborated AS (
  SELECT ts, offset_seconds FROM neighbours
  WHERE previous IS NULL OR next IS NULL OR offset_seconds IN (previous, next)
),
changes AS (
  SELECT ts, offset_seconds,
    LAG(offset_seconds) OVER (ORDER BY ts, offset_seconds) AS previous
  FROM corroborated
)
SELECT CASE WHEN previous IS NULL THEN {_BEFORE_ALL_TIME} ELSE ts END, offset_seconds
FROM changes
WHERE previous IS NULL OR previous != offset_seconds"""


def _utc_offset(ts):
    return (
        "COALESCE((SELECT o.offset_seconds FROM _tz_offset o "
        f"WHERE o.start_ts <= {ts} ORDER BY o.start_ts DESC LIMIT 1), 0)"
    )


def _local_date(ts, shift=""):
    return f"date({ts} + {_utc_offset(ts)}{shift}, 'unixepoch')"


def _span_of(table, column):
    floor = f"WHERE {column} >= {MIN_ABSOLUTE_TIMESTAMP}"
    return (
        f"SELECT (SELECT MIN({column}) FROM {table} {floor}) AS lo, "
        f"(SELECT MAX({column}) FROM {table} {floor}) AS hi"
    )


def _local_noon(day):
    noon = f"CAST(strftime('%s', {day}) AS INTEGER) + 43200"
    return f"{noon} - {_utc_offset(noon)}"


ALL_DEVICES = "*"


# Both arms read `rows`, so SQLite materializes it; the daily views mark their `samples`
# CTE NOT MATERIALIZED so that only the per-import aggregate is stored, not every sample.
def _for_each_device(rows):
    return f"""SELECT {rows}.*, d.device FROM {rows}
  JOIN device_v d ON d.import_id = {rows}.import_id
  UNION ALL
  SELECT {rows}.*, '{ALL_DEVICES}' AS device FROM {rows}"""


FIT_WEEK_ORIGIN = "1990-01-01"


def _fit_week_start(week):
    return f"date('{FIT_WEEK_ORIGIN}', '+' || (7 * {week}) || ' days')"


# MetricsBackup files repeat older states, some at the same timestamp as a newer write,
# so the import and row ids break timestamp ties.
def _last_running_load_write(period):
    return f"""samples AS NOT MATERIALIZED (
  SELECT id, import_id, timestamp, week, {period} AS period,
    impact_load, distance, running_tolerance
  FROM weekly_running_load
  WHERE timestamp IS NOT NULL AND week IS NOT NULL
),
ranked AS (
  SELECT s.*, d.device, ROW_NUMBER() OVER (
    PARTITION BY d.device, s.period
    ORDER BY s.timestamp DESC, s.import_id DESC, s.id DESC
  ) AS newest
  FROM samples s
  JOIN device_v d ON d.import_id = s.import_id
),
last AS (
  SELECT period, device, week, impact_load, distance, running_tolerance
  FROM ranked
  WHERE newest = 1
),
keyed AS (
  SELECT * FROM last
  UNION ALL
  SELECT period, '{ALL_DEVICES}', MAX(week),
    MAX(impact_load), MAX(distance), MAX(running_tolerance)
  FROM last
  GROUP BY period
)"""


# The watch can log one night twice, a partial file and then the full one: keep the longest.
def _longest_recording_of_night(start, end):
    return f"""(n.local_day IS NULL OR (n.device, n.import_id) IN (
  SELECT device, import_id FROM (
    SELECT device, import_id, ROW_NUMBER() OVER (
      PARTITION BY local_day, device ORDER BY {end} - {start} DESC, import_id DESC
    ) AS night_rank
    FROM nights
  )
  WHERE night_rank = 1
))"""


SUMMARY_FILE_TYPE = "activity_summary"


# A watch writes a SUMMARY/ file beside each Activity/ file and may rotate the Activity file
# away first, so a summary only stands in for its activity while no full twin is imported.
def _summary_with_full_twin(session, device):
    return f"""{device}.file_type IS '{SUMMARY_FILE_TYPE}' AND EXISTS (
    SELECT 1 FROM session twin
    JOIN device_v twin_device ON twin_device.import_id = twin.import_id
    WHERE twin.start_time = {session}.start_time
      AND twin_device.serial_number = {device}.serial_number
      AND twin_device.file_type IS NOT '{SUMMARY_FILE_TYPE}'
  )"""


def generate_extension_tables():
    return """CREATE TABLE IF NOT EXISTS weather_hourly (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id INTEGER NOT NULL,
    hour_timestamp INTEGER NOT NULL,
    temperature_c REAL,
    apparent_temperature_c REAL,
    relativehumidity_pct REAL,
    fetched_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S','now')),
    UNIQUE(import_id, hour_timestamp)
);
CREATE INDEX IF NOT EXISTS idx_weather_hourly_hour ON weather_hourly(hour_timestamp);

CREATE TABLE IF NOT EXISTS plane_sighting (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id INTEGER NOT NULL,
    timestamp INTEGER,
    message_index INTEGER,
    lap_trigger TEXT,
    callsign TEXT,
    icao24 TEXT,
    registration TEXT,
    aircraft_type TEXT,
    category TEXT,
    user_lat REAL,
    user_lon REAL,
    aircraft_lat REAL,
    aircraft_lon REAL,
    distance_km REAL,
    altitude_m REAL,
    route TEXT,
    dep TEXT,
    arr TEXT,
    operator TEXT,
    description TEXT,
    owner_country TEXT,
    speed_ms REAL,
    track_deg REAL,
    vertical_rate_ms REAL,
    squawk TEXT
);
CREATE INDEX IF NOT EXISTS idx_plane_sighting_timestamp ON plane_sighting(timestamp);
CREATE INDEX IF NOT EXISTS idx_plane_sighting_import_id_timestamp ON plane_sighting(import_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_plane_sighting_icao24 ON plane_sighting(icao24);"""


def generate_views():
    session_start = "COALESCE(s.start_time, s.timestamp)"
    session_offset = f"""COALESCE(
    (SELECT a.local_timestamp - a.timestamp FROM activity a
     WHERE a.import_id = s.import_id
       AND a.local_timestamp IS NOT NULL
       AND a.timestamp IS NOT NULL
     LIMIT 1),
    {_utc_offset(session_start)})"""
    sibling_start = "COALESCE(o.start_time, o.timestamp)"
    leg_start = f"""CASE WHEN EXISTS (
    SELECT 1 FROM session o
    WHERE o.import_id = s.import_id AND ({sibling_start}, o.id) < ({session_start}, s.id)
  ) THEN {session_start} ELSE {_BEFORE_ALL_TIME} END"""
    leg_end = f"""COALESCE(
    (SELECT {sibling_start} FROM session o
     WHERE o.import_id = s.import_id AND ({sibling_start}, o.id) > ({session_start}, s.id)
     ORDER BY {sibling_start}, o.id
     LIMIT 1),
    {_AFTER_ALL_TIME})"""
    sighting_offset = f"""COALESCE(
    (SELECT a.local_timestamp - a.timestamp FROM activity a
     WHERE a.import_id = ps.import_id
       AND a.local_timestamp IS NOT NULL
       AND a.timestamp IS NOT NULL
     LIMIT 1),
    {_utc_offset("ps.timestamp")})"""
    nap_start_offset = f"COALESCE(ne.start_timezone_offset * 60, {_utc_offset('ne.start_time')})"
    nap_end_offset = f"COALESCE(ne.end_timezone_offset * 60, {_utc_offset('ne.end_time')})"
    sleep_transitions = """SELECT sl.import_id, sl.timestamp, sl.sleep_level,
    LEAD(sl.timestamp) OVER (PARTITION BY sl.import_id ORDER BY sl.timestamp) AS next_ts
  FROM sleep_level sl"""
    return f"""DROP VIEW IF EXISTS device_v;
CREATE VIEW device_v AS
SELECT il.id AS import_id, il.file_id, fi.manufacturer,
  COALESCE(fi.garmin_product, fi.favero_product, fi.product_name, CAST(fi.product AS TEXT)) AS product,
  fi.serial_number,
  fi.type AS file_type,
  COALESCE(COALESCE(fi.garmin_product, fi.favero_product, fi.product_name, CAST(fi.product AS TEXT)), fi.manufacturer, 'unknown')
    || COALESCE(' ' || fi.serial_number, '') AS device
FROM _import_log il
LEFT JOIN file_id fi ON fi.id = (SELECT MIN(f.id) FROM file_id f WHERE f.import_id = il.id);

DROP VIEW IF EXISTS record_v;
CREATE VIEW record_v AS
SELECT r.*, il.file_id FROM record r
JOIN _import_log il ON r.import_id = il.id;

DROP VIEW IF EXISTS session_v;
CREATE VIEW session_v AS
SELECT s.*, il.file_id, d.device,
  d.file_type IS '{SUMMARY_FILE_TYPE}' AS summary_only,
  {session_offset} AS tz_offset_seconds,
  {session_start} + {session_offset} AS local_start_time,
  date({session_start} + {session_offset}, 'unixepoch') AS local_day,
  {leg_start} AS leg_start,
  {leg_end} AS leg_end,
  (SELECT SUM(wh.temperature_c * (
       MIN(COALESCE(s.start_time, s.timestamp) + MAX(COALESCE(s.total_elapsed_time, 0), 1), wh.hour_timestamp + 3600)
       - MAX(COALESCE(s.start_time, s.timestamp), wh.hour_timestamp)
     )) * 1.0 / NULLIF(SUM(
       MIN(COALESCE(s.start_time, s.timestamp) + MAX(COALESCE(s.total_elapsed_time, 0), 1), wh.hour_timestamp + 3600)
       - MAX(COALESCE(s.start_time, s.timestamp), wh.hour_timestamp)
     ), 0)
   FROM weather_hourly wh
   WHERE wh.import_id = s.import_id
     AND wh.hour_timestamp + 3600 > COALESCE(s.start_time, s.timestamp)
     AND wh.hour_timestamp < COALESCE(s.start_time, s.timestamp) + MAX(COALESCE(s.total_elapsed_time, 0), 1)
     AND wh.temperature_c IS NOT NULL
  ) AS weather_temperature_c,
  (SELECT SUM(wh.apparent_temperature_c * (
       MIN(COALESCE(s.start_time, s.timestamp) + MAX(COALESCE(s.total_elapsed_time, 0), 1), wh.hour_timestamp + 3600)
       - MAX(COALESCE(s.start_time, s.timestamp), wh.hour_timestamp)
     )) * 1.0 / NULLIF(SUM(
       MIN(COALESCE(s.start_time, s.timestamp) + MAX(COALESCE(s.total_elapsed_time, 0), 1), wh.hour_timestamp + 3600)
       - MAX(COALESCE(s.start_time, s.timestamp), wh.hour_timestamp)
     ), 0)
   FROM weather_hourly wh
   WHERE wh.import_id = s.import_id
     AND wh.hour_timestamp + 3600 > COALESCE(s.start_time, s.timestamp)
     AND wh.hour_timestamp < COALESCE(s.start_time, s.timestamp) + MAX(COALESCE(s.total_elapsed_time, 0), 1)
     AND wh.apparent_temperature_c IS NOT NULL
  ) AS weather_apparent_temperature_c,
  (SELECT SUM(wh.relativehumidity_pct * (
       MIN(COALESCE(s.start_time, s.timestamp) + MAX(COALESCE(s.total_elapsed_time, 0), 1), wh.hour_timestamp + 3600)
       - MAX(COALESCE(s.start_time, s.timestamp), wh.hour_timestamp)
     )) * 1.0 / NULLIF(SUM(
       MIN(COALESCE(s.start_time, s.timestamp) + MAX(COALESCE(s.total_elapsed_time, 0), 1), wh.hour_timestamp + 3600)
       - MAX(COALESCE(s.start_time, s.timestamp), wh.hour_timestamp)
     ), 0)
   FROM weather_hourly wh
   WHERE wh.import_id = s.import_id
     AND wh.hour_timestamp + 3600 > COALESCE(s.start_time, s.timestamp)
     AND wh.hour_timestamp < COALESCE(s.start_time, s.timestamp) + MAX(COALESCE(s.total_elapsed_time, 0), 1)
     AND wh.relativehumidity_pct IS NOT NULL
  ) AS weather_relativehumidity_pct
FROM session s
JOIN _import_log il ON s.import_id = il.id
JOIN device_v d ON d.import_id = s.import_id
WHERE NOT ({_summary_with_full_twin("s", "d")});

DROP VIEW IF EXISTS lap_v;
CREATE VIEW lap_v AS
SELECT l.*, il.file_id FROM lap l
JOIN _import_log il ON l.import_id = il.id
WHERE NOT EXISTS (
  SELECT 1 FROM session s
  JOIN device_v d ON d.import_id = s.import_id
  WHERE s.import_id = l.import_id
    AND (s.first_lap_index IS NULL
      OR l.message_index BETWEEN s.first_lap_index AND s.first_lap_index + s.num_laps - 1)
    AND {_summary_with_full_twin("s", "d")}
);

DROP VIEW IF EXISTS sleep_assessment_v;
CREATE VIEW sleep_assessment_v AS
WITH transitions AS (
  {sleep_transitions}
),
asleep AS (
  SELECT import_id, SUM(next_ts - timestamp) / 3600.0 AS hours
  FROM transitions
  WHERE next_ts IS NOT NULL AND sleep_level IN ('light', 'deep', 'rem')
  GROUP BY import_id
),
base AS (
  SELECT sa.*, il.file_id,
    MIN(sl.timestamp) AS sleep_start,
    MAX(sl.timestamp) AS sleep_end,
    a.hours AS sleep_hours
  FROM sleep_assessment sa
  JOIN _import_log il ON sa.import_id = il.id
  LEFT JOIN asleep a ON sa.import_id = a.import_id
  LEFT JOIN sleep_level sl ON sa.import_id = sl.import_id
  GROUP BY sa.id
),
keyed AS (
  {_for_each_device("base")}
),
nights AS (
  SELECT b.*,
    {_utc_offset("b.sleep_end")} AS tz_offset_seconds,
    {_local_date("b.sleep_end")} AS local_day
  FROM keyed b
)
SELECT n.* FROM nights n
WHERE {_longest_recording_of_night("sleep_start", "sleep_end")};

DROP VIEW IF EXISTS local_day_v;
CREATE VIEW local_day_v AS
WITH RECURSIVE span AS (
  SELECT MIN(lo) AS lo, MAX(hi) AS hi FROM (
    {_span_of("stress_level", "stress_level_time")}
    UNION ALL
    {_span_of("monitoring", "timestamp")}
    UNION ALL
    {_span_of("session", "timestamp")}
    UNION ALL
    {_span_of("sleep_level", "timestamp")}
  )
),
days(day) AS (
  SELECT {_local_date("lo")} FROM span WHERE lo IS NOT NULL
  UNION ALL
  SELECT date(day, '+1 day') FROM days, span WHERE day < {_local_date("hi")}
),
bounds AS (
  SELECT day,
    CAST(strftime('%s', day) AS INTEGER) AS midnight,
    CAST(strftime('%s', day, '+1 day') AS INTEGER) AS next_midnight
  FROM days
)
SELECT day,
  midnight - {_utc_offset("midnight")} AS start_ts,
  next_midnight - {_utc_offset("next_midnight")} AS end_ts
FROM bounds;

DROP VIEW IF EXISTS daily_steps_v;
CREATE VIEW daily_steps_v AS
WITH samples AS NOT MATERIALIZED (
  -- the watch writes each day's final counters at the next local midnight
  SELECT import_id, {_local_date("timestamp", " - 1")} AS day,
    activity_type, distance, steps, active_calories
  FROM monitoring
  WHERE timestamp IS NOT NULL
    AND (distance IS NOT NULL OR steps IS NOT NULL OR active_calories IS NOT NULL)
),
per_import AS (
  SELECT day, import_id, activity_type,
    MAX(distance) AS dist, MAX(steps) AS steps, MAX(active_calories) AS active_calories
  FROM samples
  GROUP BY day, import_id, activity_type
),
keyed AS (
  {_for_each_device("per_import")}
),
per_type AS (
  SELECT day, device, activity_type,
    MAX(dist) AS dist, MAX(steps) AS steps, MAX(active_calories) AS active_calories
  FROM keyed
  GROUP BY day, device, activity_type
)
SELECT day, device,
  {_local_noon("day")} AS day_timestamp,
  SUM(dist) / 1000.0 AS total_distance_km,
  SUM(dist) AS total_distance_m,
  SUM(steps) AS total_steps,
  SUM(active_calories) AS total_active_calories
FROM per_type
GROUP BY day, device;

DROP VIEW IF EXISTS daily_stress_v;
CREATE VIEW daily_stress_v AS
WITH samples AS NOT MATERIALIZED (
  SELECT import_id, {_local_date("stress_level_time")} AS day, stress_level_value AS value
  FROM stress_level
  WHERE stress_level_time IS NOT NULL
),
per_import AS (
  SELECT day, import_id,
    SUM(CASE WHEN value > 0 THEN value END) AS total,
    MAX(CASE WHEN value > 0 THEN value END) AS peak,
    COUNT(CASE WHEN value > 0 THEN 1 END) AS readings
  FROM samples
  GROUP BY day, import_id
),
keyed AS (
  {_for_each_device("per_import")}
)
SELECT p.day, p.device,
  {_local_noon("p.day")} AS day_timestamp,
  SUM(p.total) * 1.0 / NULLIF(SUM(p.readings), 0) AS avg_stress,
  MAX(p.peak) AS max_stress,
  SUM(p.readings) AS readings
FROM keyed p
GROUP BY p.day, p.device;

DROP VIEW IF EXISTS daily_resting_hr_v;
CREATE VIEW daily_resting_hr_v AS
WITH samples AS NOT MATERIALIZED (
  SELECT import_id, {_local_date("timestamp")} AS day,
    resting_heart_rate, current_day_resting_heart_rate
  FROM monitoring_hr_data
  WHERE timestamp IS NOT NULL AND resting_heart_rate IS NOT NULL
),
per_import AS (
  SELECT day, import_id,
    MIN(resting_heart_rate) AS resting_hr,
    MIN(current_day_resting_heart_rate) AS current_day_resting_hr
  FROM samples
  GROUP BY day, import_id
),
keyed AS (
  {_for_each_device("per_import")}
)
SELECT p.day, p.device,
  {_local_noon("p.day")} AS day_timestamp,
  MIN(p.resting_hr) AS resting_hr,
  MIN(p.current_day_resting_hr) AS current_day_resting_hr
FROM keyed p
GROUP BY p.day, p.device;

DROP VIEW IF EXISTS nap_event_v;
CREATE VIEW nap_event_v AS
SELECT ne.*, il.file_id, d.device,
  (ne.end_time - ne.start_time) / 60.0 AS nap_duration_minutes,
  ne.start_time + {nap_start_offset} AS local_start_time,
  ne.end_time + {nap_end_offset} AS local_end_time,
  date(ne.start_time + {nap_start_offset}, 'unixepoch') AS local_day
FROM nap_event ne
JOIN _import_log il ON ne.import_id = il.id
JOIN device_v d ON d.import_id = ne.import_id
WHERE ne.start_time IS NOT NULL AND ne.end_time IS NOT NULL;

DROP VIEW IF EXISTS sleep_stage_totals_v;
CREATE VIEW sleep_stage_totals_v AS
WITH transitions AS (
  {sleep_transitions}
),
totals AS (
  SELECT t.import_id, il.file_id,
    MIN(t.timestamp) AS sleep_start,
    MAX(t.timestamp) AS sleep_end,
    SUM(CASE WHEN t.sleep_level='deep'  THEN (t.next_ts - t.timestamp)/60.0 ELSE 0 END) AS deep_minutes,
    SUM(CASE WHEN t.sleep_level='light' THEN (t.next_ts - t.timestamp)/60.0 ELSE 0 END) AS light_minutes,
    SUM(CASE WHEN t.sleep_level='rem'   THEN (t.next_ts - t.timestamp)/60.0 ELSE 0 END) AS rem_minutes,
    SUM(CASE WHEN t.sleep_level='awake' THEN (t.next_ts - t.timestamp)/60.0 ELSE 0 END) AS awake_minutes
  FROM transitions t
  JOIN _import_log il ON t.import_id = il.id
  WHERE t.next_ts IS NOT NULL
  GROUP BY t.import_id, il.file_id
),
keyed AS (
  {_for_each_device("totals")}
),
nights AS (
  SELECT k.*, woke.at AS woke_at, {_local_date("woke.at")} AS local_day
  FROM keyed k
  JOIN (
    SELECT import_id, MAX(timestamp) AS at FROM sleep_level GROUP BY import_id
  ) woke ON woke.import_id = k.import_id
)
SELECT n.import_id, n.file_id, n.sleep_start, n.sleep_end,
  n.deep_minutes, n.light_minutes, n.rem_minutes, n.awake_minutes, n.local_day, n.device
FROM nights n
WHERE {_longest_recording_of_night("sleep_start", "woke_at")};

DROP VIEW IF EXISTS body_battery_v;
CREATE VIEW body_battery_v AS
SELECT sl.import_id, il.file_id, d.device,
  sl.stress_level_time AS timestamp,
  sl.body_battery AS level
FROM stress_level sl
JOIN _import_log il ON sl.import_id = il.id
JOIN device_v d ON d.import_id = sl.import_id
WHERE sl.stress_level_time IS NOT NULL AND sl.body_battery IS NOT NULL;

DROP VIEW IF EXISTS wrist_temperature_v;
CREATE VIEW wrist_temperature_v AS
WITH slots AS (
  SELECT wt.import_id, d.device,
    wt.start_time + 1800 * COALESCE(je.key, 0) AS time,
    je.value AS celsius,
    ROW_NUMBER() OVER (
      PARTITION BY d.device, wt.start_time + 1800 * COALESCE(je.key, 0)
      ORDER BY wt.timestamp DESC, wt.import_id DESC, wt.id DESC
    ) AS newest
  FROM wrist_temperature wt
  JOIN device_v d ON d.import_id = wt.import_id
  JOIN json_each(wt.temperature) je
  -- the watch writes 0, not the uint16 invalid value, for some slots without a reading
  WHERE wt.start_time IS NOT NULL AND je.value > 0
)
SELECT s.import_id, il.file_id, s.device, s.time, s.celsius
FROM slots s
JOIN _import_log il ON s.import_id = il.id
WHERE s.newest = 1;

DROP VIEW IF EXISTS daily_body_battery_v;
CREATE VIEW daily_body_battery_v AS
WITH samples AS NOT MATERIALIZED (
  SELECT import_id, {_local_date("stress_level_time")} AS day, body_battery
  FROM stress_level
  WHERE stress_level_time IS NOT NULL AND body_battery IS NOT NULL
),
per_import AS (
  SELECT day, import_id,
    MIN(body_battery) AS low,
    MAX(body_battery) AS high,
    SUM(body_battery) AS total,
    COUNT(body_battery) AS readings
  FROM samples
  GROUP BY day, import_id
),
keyed AS (
  {_for_each_device("per_import")}
)
SELECT p.day, p.device,
  {_local_noon("p.day")} AS day_timestamp,
  MIN(p.low) AS min_body_battery,
  MAX(p.high) AS max_body_battery,
  SUM(p.total) * 1.0 / SUM(p.readings) AS avg_body_battery,
  SUM(p.readings) AS readings
FROM keyed p
GROUP BY p.day, p.device;

DROP VIEW IF EXISTS weekly_running_load_v;
CREATE VIEW weekly_running_load_v AS
WITH {_last_running_load_write("week")},
weeks AS (
  SELECT k.*, {_fit_week_start("k.period")} AS week_start FROM keyed k
)
SELECT week_start, device,
  {_local_noon("week_start")} AS week_timestamp,
  impact_load,
  distance / 1000.0 AS distance_km,
  running_tolerance
FROM weeks;

DROP VIEW IF EXISTS daily_running_load_v;
CREATE VIEW daily_running_load_v AS
WITH {_last_running_load_write(_local_date("timestamp"))}
SELECT period AS day, device,
  {_local_noon("period")} AS day_timestamp,
  {_fit_week_start("week")} AS week_start,
  impact_load,
  distance / 1000.0 AS distance_km,
  running_tolerance
FROM keyed;

DROP VIEW IF EXISTS plane_sighting_v;
CREATE VIEW plane_sighting_v AS
SELECT ps.*, il.file_id,
  CASE ps.category
    WHEN 'A1' THEN 'Light'
    WHEN 'A2' THEN 'Small'
    WHEN 'A3' THEN 'Large'
    WHEN 'A4' THEN 'High-Vortex'
    WHEN 'A5' THEN 'Heavy'
    WHEN 'A6' THEN 'High Perf'
    WHEN 'A7' THEN 'Rotorcraft'
    WHEN 'B1' THEN 'Glider'
    WHEN 'B2' THEN 'Lighter-than-air'
    WHEN 'B3' THEN 'Parachutist'
    WHEN 'B4' THEN 'Ultralight'
    WHEN 'B6' THEN 'UAV'
    WHEN 'B7' THEN 'Space'
    WHEN 'C1' THEN 'Emergency Veh'
    WHEN 'C2' THEN 'Service Veh'
    WHEN 'C3' THEN 'Point Obstacle'
    WHEN 'C4' THEN 'Cluster Obstacle'
    WHEN 'C5' THEN 'Line Obstacle'
  END AS emitter_category,
  {sighting_offset} AS tz_offset_seconds,
  ps.timestamp + {sighting_offset} AS local_timestamp
FROM plane_sighting ps
JOIN _import_log il ON ps.import_id = il.id;"""


def generate_table_schema():
    parts = [generate_tracking_tables(), ""]

    for _mesg_num, mt in sorted(MESSAGE_TYPES.items()):
        parts.append(generate_table_ddl(mt.name, mt))
        parts.append("")

    parts.append(generate_extension_tables())
    return "\n".join(parts)


def generate_full_schema():
    return f"{generate_table_schema()}\n\n{generate_views()}"


def get_table_columns(message_name):
    for mt in MESSAGE_TYPES.values():
        if mt.name == message_name:
            cols = {*RESERVED_COLUMNS, EXTRA_COLUMN}
            for name, _ in _collect_columns(mt):
                cols.add(name)
            return cols
    return None


def date_time_columns():
    columns = {}
    for mt in MESSAGE_TYPES.values():
        for field in mt.fields.values():
            for f in [field, *(getattr(field, "subfields", None) or ())]:
                name = f.name.lower()
                if f.type.name in DATE_TIME_TYPES and (mt.name, name) not in SYSTEM_TIME_FIELDS:
                    columns.setdefault(mt.name, [])
                    if name not in columns[mt.name]:
                        columns[mt.name].append(name)
    return columns


def string_columns():
    columns = {}
    for mt in MESSAGE_TYPES.values():
        for field in mt.fields.values():
            for f in [field, *(getattr(field, "subfields", None) or ())]:
                if _get_base_type_id(f) == _STRING_BASE_TYPE:
                    columns.setdefault(mt.name, set()).add(f.name.lower())
    return columns


def enum_columns():
    columns = {}
    for mt in MESSAGE_TYPES.values():
        seen = set()
        for field in mt.fields.values():
            for f in [field, *(getattr(field, "subfields", None) or ())]:
                name = f.name.lower()
                if name in seen or name in RESERVED_COLUMNS:
                    continue
                seen.add(name)
                if (
                    getattr(f.type, "values", None)
                    and f.scale is None
                    and f.offset is None
                    and f.type.name not in DATE_TIME_TYPES
                ):
                    columns.setdefault(mt.name, {})[name] = f.type.name
    return columns


def enum_value_maps():
    types = {t for cols in enum_columns().values() for t in cols.values()}
    return {
        name: {str(raw): label for raw, label in FIELD_TYPES[name].values.items()}
        for name in sorted(types)
    }


def _column_name(field):
    name = field.name.lower()
    return None if name in RESERVED_COLUMNS else name


def _identity(field):
    is_float = _get_base_type_id(field) in _FLOAT_BASE_TYPES
    return [_column_name(field), field.type.name, field.scale, field.offset, is_float]


def _subfield_key(def_num, subfield):
    refs = sorted((ref.def_num, ref.raw_value) for ref in subfield.ref_fields)
    return f"{def_num}:" + ",".join(f"{ref}={raw}" for ref, raw in refs)


def field_identities():
    identities = {}
    for mesg_num, mt in MESSAGE_TYPES.items():
        fields = {}
        for def_num, field in mt.fields.items():
            fields[str(def_num)] = _identity(field)
            for sf in getattr(field, "subfields", None) or ():
                fields[_subfield_key(def_num, sf)] = _identity(sf)
        identities[str(mesg_num)] = {"table": mt.name, "fields": fields}
    return identities


def newly_documented(undecoded):
    if any(mesg_num in MESSAGE_TYPES for mesg_num in undecoded.get("messages", ())):
        return True
    for mesg_num, def_nums in undecoded.get("fields", {}).items():
        mt = MESSAGE_TYPES.get(int(mesg_num))
        if mt is not None and any(def_num in mt.fields for def_num in def_nums):
            return True
    return False


def message_table_column_specs():
    specs = {}
    for mt in MESSAGE_TYPES.values():
        cols = []
        if _has_timestamp(mt):
            cols.append(("timestamp", "INTEGER"))
        cols.extend(_collect_columns(mt))
        specs[mt.name] = cols
    return specs


def _ddl_column_specs(ddl):
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(ddl)
        specs = {}
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name != 'sqlite_sequence'"
        ).fetchall()
        for (table,) in tables:
            specs[table] = [
                (row[1], row[2]) for row in conn.execute(f'PRAGMA table_info("{table}")')
            ]
        return specs
    finally:
        conn.close()


def _schema_master_rows():
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(generate_full_schema())
        return conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master"
            " WHERE sql IS NOT NULL ORDER BY rowid"
        ).fetchall()
    finally:
        conn.close()


def schema_objects():
    rows = _schema_master_rows()
    tables = {name: sql for kind, name, _, sql in rows if kind == "table"}
    indexes = {}
    for kind, _, table, sql in rows:
        if kind == "index":
            indexes.setdefault(table, []).append(sql)
    return tables, indexes


# The SQL as SQLite stores it, which normalises the CREATE VIEW prefix, so it compares
# equal to what an existing database holds.
def view_objects():
    return [(name, sql) for kind, name, _, sql in _schema_master_rows() if kind == "view"]


def extension_table_column_specs():
    """Column specs for hand-written tables in generate_extension_tables(),
    derived from that DDL so it can't drift out of sync like message_table_column_specs()."""
    return _ddl_column_specs(generate_extension_tables())


# Kept out of all_table_column_specs() so tracking columns don't count as schema drift.
def tracking_table_column_specs():
    return _ddl_column_specs(generate_tracking_tables())


def all_table_column_specs():
    specs = dict(message_table_column_specs())
    specs.update(extension_table_column_specs())
    return specs


def schema_fingerprint():
    canonical = json.dumps(
        {t: sorted(c) for t, c in all_table_column_specs().items()},
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()

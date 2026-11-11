from datetime import UTC, datetime, timedelta

import pytest

from grafit.demo.fitwrite import FitWriter
from grafit.importer import import_file

HOUR = 3600
EDT, EST = -4 * HOUR, -5 * HOUR
BEFORE_ALL_TIME = -(2**63)


def _utc(*args):
    return int(datetime(*args, tzinfo=UTC).timestamp())


def _observe(db, table, ts, offset):
    db.insert_rows(table, [{"import_id": 1, "timestamp": ts, "local_timestamp": ts + offset}])


def _refresh(db):
    db.refresh_tz_offsets()
    db.conn.commit()


def _offsets(db):
    rows = db.conn.execute("SELECT start_ts, offset_seconds FROM _tz_offset ORDER BY start_ts")
    return [tuple(row) for row in rows]


def _stress(db, *timestamps):
    db.insert_rows(
        "stress_level",
        [{"import_id": 1, "stress_level_time": ts, "stress_level_value": 30} for ts in timestamps],
    )


def test_offsets_come_from_device_local_timestamps(db):
    dst = _utc(2026, 3, 9, 4)
    _observe(db, "monitoring_info", _utc(2026, 3, 7, 5), EST)
    _observe(db, "monitoring_info", dst, EDT)
    _observe(db, "activity", _utc(2026, 3, 9, 15), EDT)
    _observe(db, "skin_temp_overnight", _utc(2026, 3, 10, 11), EDT)
    _observe(db, "timestamp_correlation", _utc(2026, 3, 10, 5), EST)
    _refresh(db)
    assert _offsets(db) == [(BEFORE_ALL_TIME, EST), (dst, EDT)]


def test_daily_steps_credit_midnight_totals_to_the_day_they_close(db):
    _observe(db, "monitoring_info", _utc(2026, 4, 19, 4), EDT)
    _refresh(db)
    midnight = _utc(2026, 4, 20, 4)
    counters = [
        (_utc(2026, 4, 19, 18), "walking", 3000),
        (midnight, "walking", 4140),
        (midnight, "running", 7271),
        (midnight + 900, "walking", 12),
    ]
    db.insert_rows(
        "monitoring",
        [
            {"import_id": 1, "timestamp": ts, "activity_type": kind, "steps": steps}
            for ts, kind, steps in counters
        ],
    )
    rows = db.conn.execute("SELECT day, total_steps FROM daily_steps_v ORDER BY day")
    assert [tuple(row) for row in rows] == [("2026-04-19", 11411), ("2026-04-20", 12)]


def test_daily_stress_follows_a_dst_change(db):
    _observe(db, "monitoring_info", _utc(2026, 3, 7, 12), EST)
    _observe(db, "monitoring_info", _utc(2026, 3, 8, 12), EDT)
    _refresh(db)
    _stress(db, _utc(2026, 3, 8, 4, 30), _utc(2026, 3, 9, 3, 30))
    days = [row["day"] for row in db.conn.execute("SELECT day FROM daily_stress_v ORDER BY day")]
    assert days == ["2026-03-07", "2026-03-08"]


def test_views_fall_back_to_utc_without_observations(db):
    _refresh(db)
    _stress(db, _utc(2026, 4, 20, 3))
    (row,) = db.conn.execute("SELECT day, day_timestamp FROM daily_stress_v").fetchall()
    assert (row["day"], row["day_timestamp"]) == ("2026-04-20", _utc(2026, 4, 20, 12))


def test_daily_views_are_stamped_at_local_noon(db):
    _observe(db, "monitoring_info", _utc(2026, 4, 19, 4), EDT)
    _refresh(db)
    _stress(db, _utc(2026, 4, 20, 2))
    (row,) = db.conn.execute("SELECT day, day_timestamp FROM daily_stress_v").fetchall()
    assert (row["day"], row["day_timestamp"]) == ("2026-04-19", _utc(2026, 4, 19, 16))


def test_sleep_is_dated_by_the_local_wake_day(db):
    tokyo = 9 * HOUR
    _observe(db, "monitoring_info", _utc(2026, 4, 19), tokyo)
    _refresh(db)
    sleep = db.log_import("sleep", "/Sleep/s.fit", "Sleep_s", "Sleep", 1, 1)
    db.insert_rows("sleep_assessment", [{"import_id": sleep, "overall_sleep_score": 80}])
    db.insert_rows(
        "sleep_level",
        [
            {"import_id": sleep, "timestamp": _utc(2026, 4, 19, 14, 30), "sleep_level": "light"},
            {"import_id": sleep, "timestamp": _utc(2026, 4, 19, 22, 30), "sleep_level": "awake"},
        ],
    )
    night = db.conn.execute(
        "SELECT local_day, tz_offset_seconds FROM sleep_assessment_v"
    ).fetchone()
    assert (night["local_day"], night["tz_offset_seconds"]) == ("2026-04-20", tokyo)
    stages = db.conn.execute("SELECT local_day FROM sleep_stage_totals_v").fetchone()
    assert stages["local_day"] == "2026-04-20"


def test_a_night_recorded_twice_keeps_the_longer_recording(db):
    _observe(db, "monitoring_info", _utc(2024, 1, 20), EST)
    _refresh(db)
    start = _utc(2024, 1, 20, 8, 5)
    for file_hash, wake in (
        ("partial", _utc(2024, 1, 20, 12, 39)),
        ("full", _utc(2024, 1, 20, 15, 27)),
    ):
        import_id = db.log_import(file_hash, f"/Sleep/{file_hash}.fit", file_hash, "Sleep", 1, 1)
        db.insert_rows("sleep_assessment", [{"import_id": import_id, "overall_sleep_score": 80}])
        db.insert_rows(
            "sleep_level",
            [
                {"import_id": import_id, "timestamp": start, "sleep_level": "light"},
                {"import_id": import_id, "timestamp": wake - 600, "sleep_level": "deep"},
                {"import_id": import_id, "timestamp": wake, "sleep_level": "awake"},
            ],
        )
    for view in ("sleep_assessment_v", "sleep_stage_totals_v"):
        rows = db.conn.execute(f"SELECT device, local_day, file_id FROM {view} ORDER BY device")
        assert [tuple(row) for row in rows] == [
            ("*", "2024-01-20", "full"),
            ("unknown", "2024-01-20", "full"),
        ]


def test_naps_prefer_their_own_timezone_offset(db):
    _observe(db, "monitoring_info", _utc(2026, 4, 1), EDT)
    _refresh(db)
    nap_file = db.log_import("nap", "/Sleep/n.fit", "Sleep_n", "Sleep", 1, 1)
    start = _utc(2026, 4, 12, 1, 15)
    naps = [
        {"start_time": start, "start_timezone_offset": 60, "end_timezone_offset": 60},
        {"start_time": start + 7200, "start_timezone_offset": None, "end_timezone_offset": None},
    ]
    db.insert_rows(
        "nap_event",
        [dict(nap, import_id=nap_file, end_time=nap["start_time"] + 1800) for nap in naps],
    )
    rows = db.conn.execute(
        "SELECT local_start_time - start_time, local_day FROM nap_event_v ORDER BY start_time"
    )
    assert [tuple(row) for row in rows] == [(HOUR, "2026-04-12"), (EDT, "2026-04-11")]


def test_local_days_have_their_true_length(db):
    _observe(db, "monitoring_info", _utc(2026, 3, 7, 5), EST)
    _observe(db, "monitoring_info", _utc(2026, 3, 8, 12), EDT)
    _refresh(db)
    _stress(db, _utc(2026, 3, 7, 12), _utc(2026, 3, 9, 12))
    rows = db.conn.execute("SELECT day, start_ts, end_ts FROM local_day_v ORDER BY day")
    days = {row["day"]: (row["start_ts"], row["end_ts"]) for row in rows}
    assert list(days) == ["2026-03-07", "2026-03-08", "2026-03-09"]
    assert days["2026-03-07"] == (_utc(2026, 3, 7, 5), _utc(2026, 3, 8, 5))
    assert days["2026-03-08"] == (_utc(2026, 3, 8, 5), _utc(2026, 3, 9, 4))


def test_local_days_ignore_pre_sync_timestamps(db):
    db.insert_rows("session", [{"import_id": 1, "timestamp": 1234}])
    db.insert_rows("monitoring", [{"import_id": 1, "timestamp": 0}])
    _stress(db, _utc(2026, 3, 7, 12), _utc(2026, 3, 8, 12))
    rows = db.conn.execute("SELECT day FROM local_day_v ORDER BY day")
    assert [row["day"] for row in rows] == ["2026-03-07", "2026-03-08"]


def test_import_and_purge_keep_offsets_current(db, tmp_path):
    when = datetime(2026, 4, 19, 4, tzinfo=UTC)
    writer = FitWriter()
    writer.add("file_id", type="monitoring_b", manufacturer="garmin", time_created=when)
    writer.add("monitoring_info", timestamp=when, local_timestamp=when + timedelta(seconds=EDT))
    path = tmp_path / "Monitor" / "M0000000.FIT"
    path.parent.mkdir()
    path.write_bytes(writer.build())

    result = import_file(db, path)
    assert _offsets(db) == [(BEFORE_ALL_TIME, EDT)]
    db.purge_file(result.file_hash)
    assert _offsets(db) == []


def test_a_lone_offset_does_not_move_day_boundaries(db):
    blip = _utc(2026, 4, 19, 23)
    _observe(db, "monitoring_info", blip - 12 * HOUR, EDT)
    _observe(db, "monitoring_info", blip, HOUR)
    _observe(db, "monitoring_info", blip + 12 * HOUR, EDT)
    _refresh(db)
    assert _offsets(db) == [(BEFORE_ALL_TIME, EDT)]
    _stress(db, blip - 12 * HOUR, blip + 30 * 60, blip + 12 * HOUR)
    lengths = {row[0] for row in db.conn.execute("SELECT end_ts - start_ts FROM local_day_v")}
    assert lengths == {24 * HOUR}
    days = [row["day"] for row in db.conn.execute("SELECT day FROM daily_stress_v ORDER BY day")]
    assert days == ["2026-04-19", "2026-04-20"]


CST, CET = -6 * HOUR, HOUR


@pytest.mark.parametrize(
    ("observations", "expected"),
    [
        ([("monitoring_info", EST), ("monitoring_info", CET), ("monitoring_info", EST)], [EST]),
        (
            [("monitoring_info", EST), ("monitoring_info", CET), ("monitoring_info", CST)],
            [EST, (2, CST)],
        ),
        (
            [
                ("monitoring_info", EST),
                ("activity", CET),
                ("skin_temp_overnight", CET),
                ("monitoring_info", EST),
            ],
            [EST, (1, CET), (3, EST)],
        ),
        ([("monitoring_info", offset) for offset in (EST, CET, EST, CET, EST)], [EST]),
        ([("monitoring_info", EST), ("monitoring_info", EST), ("activity", CET)], [EST, (2, CET)]),
    ],
    ids=["reverting", "between-two-others", "corroborated-trip", "flapping", "latest-stands"],
)
def test_offset_change_points(db, observations, expected):
    start = _utc(2026, 4, 1)
    for index, (table, offset) in enumerate(observations):
        _observe(db, table, start + index * 12 * HOUR, offset)
    _refresh(db)
    first, *changes = expected
    assert _offsets(db) == [(BEFORE_ALL_TIME, first)] + [
        (start + index * 12 * HOUR, offset) for index, offset in changes
    ]


def test_a_duplicated_observation_does_not_corroborate_itself(db):
    blip = _utc(2026, 4, 19, 23)
    _observe(db, "monitoring_info", blip - 12 * HOUR, EST)
    _observe(db, "monitoring_info", blip, CET)
    _observe(db, "activity", blip, CET)
    _observe(db, "monitoring_info", blip + 12 * HOUR, EST)
    _refresh(db)
    assert _offsets(db) == [(BEFORE_ALL_TIME, EST)]

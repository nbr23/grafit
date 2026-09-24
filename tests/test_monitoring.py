from datetime import datetime, timedelta, timezone

from fitparse import FitFile

from grafit.demo.fitwrite import FitWriter, timestamp_16
from grafit.importer import import_file

T0 = datetime(2026, 3, 17, 4, 0, tzinfo=timezone.utc)
WALKING = {"activity_type": "walking", "intensity": 3}
CYCLING = {"activity_type": "cycling", "intensity": 5}


def _monitor_file(tmp_path, messages):
    writer = FitWriter()
    writer.add("file_id", type="monitoring_b", manufacturer="garmin", time_created=T0)
    writer.add("monitoring_info", timestamp=T0, local_timestamp=T0 - timedelta(hours=4))
    for name, fields in messages:
        writer.add(name, **fields)
    path = tmp_path / "Monitor" / "M0000000.FIT"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(writer.build())
    return path


def _import(db, tmp_path, messages):
    assert import_file(db, _monitor_file(tmp_path, messages)).status == "success"


def _monitoring(db, where):
    return db.conn.execute(f"SELECT * FROM monitoring WHERE {where} ORDER BY id").fetchall()


def _unix(when):
    return int(when.timestamp())


def test_timestamp_16_ignores_timestamps_that_run_ahead_of_the_monitoring_stream(db, tmp_path):
    sample = T0 + timedelta(seconds=60)
    _import(
        db,
        tmp_path,
        [
            (
                "respiration_rate",
                {"timestamp": T0 + timedelta(seconds=300), "respiration_rate": 14},
            ),
            ("monitoring", {"timestamp_16": timestamp_16(sample), "heart_rate": 61}),
        ],
    )
    (row,) = _monitoring(db, "heart_rate IS NOT NULL")
    assert row["timestamp"] == _unix(sample)


def test_timestamp_16_rolls_over_across_long_gaps(db, tmp_path):
    samples = [T0 + timedelta(seconds=30000 * step) for step in range(1, 6)]
    _import(
        db,
        tmp_path,
        [
            ("monitoring", {"timestamp_16": timestamp_16(when), "heart_rate": 60})
            for when in samples
        ],
    )
    rows = _monitoring(db, "heart_rate IS NOT NULL")
    assert [row["timestamp"] for row in rows] == [_unix(when) for when in samples]


def test_fitparse_leaves_component_typed_cycles_unresolved(tmp_path):
    path = _monitor_file(
        tmp_path,
        [
            (
                "monitoring",
                {
                    "timestamp_16": timestamp_16(T0),
                    "current_activity_type_intensity": WALKING,
                    "steps": 1739,
                },
            )
        ],
    )
    (message,) = FitFile(str(path)).get_messages("monitoring")
    assert message.get_value("activity_type") == "walking"
    assert message.get_value("cycles") == 869.5
    assert message.get_value("steps") is None


def test_component_activity_type_resolves_cycles_to_steps_and_strokes(db, tmp_path):
    when = timestamp_16(T0 + timedelta(minutes=15))
    _import(
        db,
        tmp_path,
        [
            (
                "monitoring",
                {"timestamp_16": when, "current_activity_type_intensity": WALKING, "steps": 1739},
            ),
            (
                "monitoring",
                {"timestamp_16": when, "current_activity_type_intensity": CYCLING, "cycles": 420},
            ),
        ],
    )
    walking, cycling = _monitoring(db, "current_activity_type_intensity IS NOT NULL")
    assert walking["activity_type"] == "walking"
    assert (walking["steps"], walking["cycles"]) == (1739, None)
    assert cycling["activity_type"] == "cycling"
    assert (cycling["strokes"], cycling["cycles"]) == (420, None)


def test_overflow_rows_get_the_resolved_timestamp(db, tmp_path):
    sample = T0 + timedelta(minutes=5)
    _import(
        db,
        tmp_path,
        [("monitoring", {"timestamp_16": timestamp_16(sample), "_raw": {35: ("uint16", 7)}})],
    )
    row = db.conn.execute(
        "SELECT timestamp FROM _field_overflow "
        "WHERE message_type = 'monitoring' AND field_name = 'unknown_35'"
    ).fetchone()
    assert row["timestamp"] == _unix(sample)

import pytest

from grafit.schema import ALL_DEVICES

CURRENT = "fr945 3141592653"
LEGACY = "fr235 2718281828"

DAILY_VIEWS = {
    "daily_steps_v": "day",
    "daily_stress_v": "day",
    "daily_resting_hr_v": "day",
    "daily_body_battery_v": "day",
    "sleep_assessment_v": "local_day",
    "sleep_stage_totals_v": "local_day",
    "weekly_running_load_v": "week_start",
    "daily_running_load_v": "day",
}

POPULATED = {
    "session_v": "SELECT COUNT(*) FROM session_v WHERE device = :device",
    "daily_steps_v": "SELECT COUNT(*) FROM daily_steps_v WHERE device = :device",
    "daily_stress_v": "SELECT COUNT(*) FROM daily_stress_v WHERE device = :device",
    "daily_resting_hr_v": "SELECT COUNT(*) FROM daily_resting_hr_v WHERE device = :device",
    "sleep_stage_totals_v": "SELECT COUNT(*) FROM sleep_stage_totals_v WHERE device = :device",
    "monitoring heart rate": """SELECT COUNT(*) FROM monitoring
        WHERE heart_rate IS NOT NULL
          AND import_id IN (SELECT import_id FROM device_v WHERE device = :device)""",
    "body_battery_v": "SELECT COUNT(*) FROM body_battery_v WHERE device = :device",
    "daily_body_battery_v": "SELECT COUNT(*) FROM daily_body_battery_v WHERE device = :device",
    "sleep_assessment_v": "SELECT COUNT(*) FROM sleep_assessment_v WHERE device = :device",
    "hrv_status_summary": """SELECT COUNT(*) FROM hrv_status_summary
        WHERE import_id IN (SELECT import_id FROM device_v WHERE device = :device)""",
    "skin_temp_overnight": """SELECT COUNT(*) FROM skin_temp_overnight
        WHERE import_id IN (SELECT import_id FROM device_v WHERE device = :device)""",
    "sleep_disruption_overnight_severity": """SELECT COUNT(*)
        FROM sleep_disruption_overnight_severity
        WHERE import_id IN (SELECT import_id FROM device_v WHERE device = :device)""",
    "max_met_data": """SELECT COUNT(*) FROM max_met_data
        WHERE import_id IN (SELECT import_id FROM device_v WHERE device = :device)""",
    "split_summary": """SELECT COUNT(*) FROM split_summary
        WHERE import_id IN (SELECT import_id FROM device_v WHERE device = :device)""",
    "wrist_temperature_v": "SELECT COUNT(*) FROM wrist_temperature_v WHERE device = :device",
    "impact_load": """SELECT COUNT(*) FROM session_v
        WHERE device = :device AND impact_load IS NOT NULL""",
    "weekly_running_load_v": "SELECT COUNT(*) FROM weekly_running_load_v WHERE device = :device",
    "daily_running_load_v": "SELECT COUNT(*) FROM daily_running_load_v WHERE device = :device",
    "running_tolerance": """SELECT COUNT(*) FROM running_tolerance
        WHERE import_id IN (SELECT import_id FROM device_v WHERE device = :device)""",
}

KNOWN_EMPTY = {
    CURRENT: set(),
    LEGACY: {
        "body_battery_v",
        "daily_body_battery_v",
        "sleep_assessment_v",
        "hrv_status_summary",
        "skin_temp_overnight",
        "sleep_disruption_overnight_severity",
        "wrist_temperature_v",
        "impact_load",
        "weekly_running_load_v",
        "daily_running_load_v",
        "running_tolerance",
    },
}


def _rows(db, view, device):
    rows = db.conn.execute(f"SELECT * FROM {view} WHERE device = ?", (device,)).fetchall()
    return {row[DAILY_VIEWS[view]]: dict(row) for row in rows}


def _without_device(row):
    return {key: value for key, value in row.items() if key != "device"}


def test_device_v_names_each_file_by_its_watch(two_device_db, demo_tree, legacy_tree):
    rows = two_device_db.conn.execute(
        "SELECT il.file_path, d.device FROM device_v d JOIN _import_log il ON il.id = d.import_id"
    ).fetchall()
    expected = {str(demo_tree): CURRENT, str(legacy_tree): LEGACY}
    assert rows
    for path, device in rows:
        root = next(root for root in expected if path.startswith(root))
        assert device == expected[root], path


@pytest.mark.parametrize("device", [CURRENT, LEGACY])
@pytest.mark.parametrize("source", sorted(POPULATED))
def test_each_device_populates_its_sources_or_is_known_empty(two_device_db, device, source):
    count = two_device_db.conn.execute(POPULATED[source], {"device": device}).fetchone()[0]
    if source in KNOWN_EMPTY[device]:
        assert count == 0
    else:
        assert count > 0


def test_the_devices_overlap(two_device_db):
    current = set(_rows(two_device_db, "daily_stress_v", CURRENT))
    legacy = set(_rows(two_device_db, "daily_stress_v", LEGACY))
    assert current - legacy and legacy - current and current & legacy


@pytest.mark.parametrize("view", sorted(DAILY_VIEWS))
def test_all_devices_row_is_the_device_row_on_single_device_days(two_device_db, view):
    everything = _rows(two_device_db, view, ALL_DEVICES)
    per_device = [_rows(two_device_db, view, device) for device in (CURRENT, LEGACY)]
    single = 0
    for day, row in everything.items():
        present = [rows[day] for rows in per_device if day in rows]
        if len(present) == 1:
            single += 1
            assert _without_device(row) == _without_device(present[0]), day
    assert single


def _overlap(db, view):
    everything = _rows(db, view, ALL_DEVICES)
    current, legacy = (_rows(db, view, device) for device in (CURRENT, LEGACY))
    days = sorted(set(current) & set(legacy))
    assert days
    return [(everything[day], current[day], legacy[day]) for day in days]


def test_overlap_days_blend_counters_by_the_highest_count(two_device_db):
    for blended, *devices in _overlap(two_device_db, "daily_steps_v"):
        assert blended["total_steps"] >= max(row["total_steps"] for row in devices)
        assert blended["total_steps"] <= sum(row["total_steps"] for row in devices)


def test_overlap_days_pool_stress_readings(two_device_db):
    for blended, *devices in _overlap(two_device_db, "daily_stress_v"):
        assert blended["readings"] == sum(row["readings"] for row in devices)
        assert blended["max_stress"] == max(row["max_stress"] for row in devices)
        assert blended["avg_stress"] == pytest.approx(
            sum(row["avg_stress"] * row["readings"] for row in devices) / blended["readings"]
        )


def test_overlap_days_keep_the_lowest_resting_heart_rate(two_device_db):
    for blended, *devices in _overlap(two_device_db, "daily_resting_hr_v"):
        assert blended["resting_hr"] == min(row["resting_hr"] for row in devices)


def test_overlap_nights_keep_the_longest_recording(two_device_db):
    for blended, *devices in _overlap(two_device_db, "sleep_stage_totals_v"):
        longest = max(
            devices, key=lambda row: (row["sleep_end"] - row["sleep_start"], row["import_id"])
        )
        assert blended["import_id"] == longest["import_id"]

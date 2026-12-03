import json
import re
from datetime import UTC, datetime, timedelta
from importlib import resources

import pytest
from fitparse.profile import MESSAGE_TYPES

from grafit.demo.fitwrite import FitWriter
from grafit.importer import import_file
from grafit.schema import ALL_DEVICES, SUMMARY_FILE_TYPE

DASHBOARDS = resources.files("grafit") / "provisioning" / "dashboards"
MACRO = re.compile(r"\$\{?(\w+)\}?")

AGGREGATING_VIEWS = {
    "daily_steps_v",
    "daily_stress_v",
    "daily_resting_hr_v",
    "daily_body_battery_v",
    "sleep_assessment_v",
    "sleep_stage_totals_v",
    "weekly_running_load_v",
    "daily_running_load_v",
}
PER_ROW_VIEWS = {"session_v", "nap_event_v", "body_battery_v", "wrist_temperature_v"}
DEVICE_FILTER = "FROM device_v WHERE '$device' IN ('*', device)"
NIGHT_FILTER = "import_id = (SELECT import_id FROM sleep_assessment_v"
NIGHT_DISRUPTION_FILTER = "import_id = (SELECT import_id FROM disruption)"
PER_ROW_FILTER = re.compile(r"'\$device' IN \('\*', (?:\w+\.)?device\)")
RELATION = re.compile(r"\b(?:FROM|JOIN)\s+(\w+)", re.IGNORECASE)
UNKEYED_PANELS = {"table", "geomap"}
# Panels only read records joined to their session, which carries the filter.
MESSAGE_TABLES = {message.name for message in MESSAGE_TYPES.values()} - {"record"}

DEVICES = ["all", "current", "legacy"]


def _panels(dashboard):
    for panel in dashboard.get("panels", []):
        yield panel
        yield from panel.get("panels", []) or []


def _dashboards():
    for path in sorted(DASHBOARDS.iterdir(), key=lambda p: p.name):
        if path.name.endswith(".json"):
            yield path.name.removesuffix(".json"), json.loads(path.read_text(encoding="utf-8"))


def _has_device_variable(dashboard):
    return any(v["name"] == "device" for v in dashboard.get("templating", {}).get("list", []))


def _targets():
    for name, dashboard in _dashboards():
        for panel in _panels(dashboard):
            for target in panel.get("targets") or []:
                if "rawQueryText" in target:
                    label = f"{name}:{panel.get('id')}:{panel.get('title')}:{target.get('refId')}"
                    yield pytest.param(name, panel, target, id=label)


def _queries():
    for name, dashboard in _dashboards():
        for variable in dashboard.get("templating", {}).get("list", []):
            if variable.get("type") == "query":
                yield pytest.param(name, variable["query"], id=f"{name}:${variable['name']}")
    for param in _targets():
        name, _panel, target = param.values
        yield pytest.param(name, target["rawQueryText"], id=param.id)


def _device_queries():
    for name, dashboard in _dashboards():
        if not _has_device_variable(dashboard):
            continue
        for variable in dashboard["templating"]["list"]:
            if variable.get("type") == "query" and variable["name"] != "device":
                yield pytest.param(variable["query"], id=f"{name}:${variable['name']}")
        for panel in _panels(dashboard):
            for target in panel.get("targets") or []:
                if "rawQueryText" in target:
                    label = f"{name}:{panel.get('id')}:{panel.get('title')}:{target.get('refId')}"
                    yield pytest.param(target["rawQueryText"], id=label)


def _variables(database, device=ALL_DEVICES):
    def first(sql):
        return database.conn.execute(sql).fetchone()[0]

    day = first(f"SELECT MAX(local_day) FROM sleep_assessment_v WHERE device = '{ALL_DEVICES}'")
    low, high = database.conn.execute(
        "SELECT MIN(timestamp), MAX(timestamp) FROM session"
    ).fetchone()
    return {
        "__from": str(low * 1000),
        "__to": str(high * 1000),
        "day": day,
        "prev_day": first(f"SELECT date('{day}', '-1 day')"),
        "activity_type": "running",
        "activity": str(
            first(
                "SELECT id FROM session_v WHERE sport = 'running' ORDER BY timestamp DESC LIMIT 1"
            )
        ),
        "sport": "%",
        "device": device,
    }


DASHBOARD_VARIABLES = {"records": {"sport": "running"}}


def _substitute(sql, variables, dashboard):
    values = {**variables, **DASHBOARD_VARIABLES.get(dashboard, {})}
    return MACRO.sub(lambda match: values[match.group(1)], sql)


@pytest.fixture(scope="module")
def variables(demo_db):
    return _variables(demo_db)


@pytest.fixture(scope="module")
def device_names(two_device_db):
    def named(product):
        sql = "SELECT DISTINCT device FROM device_v WHERE product = ?"
        (row,) = two_device_db.conn.execute(sql, (product,)).fetchall()
        return row[0]

    return {"all": ALL_DEVICES, "current": named("fr945"), "legacy": named("fr235")}


@pytest.mark.parametrize("dashboard, query", list(_queries()))
def test_dashboard_query_runs_against_the_demo_database(demo_db, variables, dashboard, query):
    demo_db.conn.execute(_substitute(query, variables, dashboard)).fetchall()


@pytest.mark.parametrize("_dashboard, _panel, target", list(_targets()))
def test_query_text_matches_raw_query_text(_dashboard, _panel, target):
    assert target["queryText"] == target["rawQueryText"]


@pytest.mark.parametrize("device", DEVICES)
@pytest.mark.parametrize("dashboard, query", list(_queries()))
def test_dashboard_query_runs_for_each_device(
    two_device_db, device_names, dashboard, query, device
):
    variables = _variables(two_device_db, device_names[device])
    two_device_db.conn.execute(_substitute(query, variables, dashboard)).fetchall()


# All blends per-row sources on purpose (two watches log the same nap), so only one device is keyed.
@pytest.mark.parametrize("device", ["current", "legacy"])
@pytest.mark.parametrize("dashboard, panel, target", list(_targets()))
def test_panel_rows_are_one_per_point_for_a_device(
    two_device_db, device_names, dashboard, panel, target, device
):
    if panel["type"] in UNKEYED_PANELS:
        return
    variables = _variables(two_device_db, device_names[device])
    cursor = two_device_db.conn.execute(_substitute(target["rawQueryText"], variables, dashboard))
    columns = [column[0] for column in cursor.description]
    keys = [
        tuple(
            value
            for column, value in zip(columns, row, strict=True)
            if column == "time" or isinstance(value, str)
        )
        for row in cursor.fetchall()
    ]
    assert len(keys) == len(set(keys))


@pytest.mark.parametrize("query", list(_device_queries()))
def test_device_dashboards_filter_every_device_keyed_source(query):
    if "'$activity'" in query:
        return
    relations = RELATION.findall(query)
    device_v_filters = query.count(DEVICE_FILTER)
    assert sum(r in AGGREGATING_VIEWS for r in relations) <= query.count("device = '$device'")
    assert sum(r in PER_ROW_VIEWS for r in relations) <= (
        len(PER_ROW_FILTER.findall(query)) - device_v_filters
    )
    assert sum(r in MESSAGE_TABLES for r in relations) <= (
        device_v_filters + query.count(NIGHT_FILTER) + query.count(NIGHT_DISRUPTION_FILTER)
    )


LEG_START = datetime(2026, 3, 14, 15, 0, tzinfo=UTC)
RECORD_INTERVAL_S = 3
LEGS = (
    {"sport": "running", "seconds": 1200, "speed": 3.0, "laps": 2, "zones": [60.0, 1140.0]},
    {"sport": "cycling", "seconds": 1500, "speed": 8.0, "laps": 1, "zones": [300.0, 1200.0]},
)


def _dashboard(name):
    return json.loads((DASHBOARDS / f"{name}.json").read_text(encoding="utf-8"))


def _dashboard_target(name, title):
    (panel,) = [p for p in _panels(_dashboard(name)) if p.get("title") == title]
    return panel["targets"][0]["rawQueryText"]


def _dashboard_variable(name, variable):
    (match,) = [v for v in _dashboard(name)["templating"]["list"] if v["name"] == variable]
    return match["query"]


def _run(database, sql, **values):
    variables = {"device": ALL_DEVICES, **values}
    return database.conn.execute(MACRO.sub(lambda m: variables[m.group(1)], sql)).fetchall()


def _rows(database, name, title, **values):
    return _run(database, _dashboard_target(name, title), **values)


def _activity_file(tmp_path, legs, start=LEG_START, distances=None, serial=None, summary=False):
    writer = FitWriter()
    writer.add(
        "file_id",
        type=SUMMARY_FILE_TYPE if summary else "activity",
        manufacturer="garmin",
        serial_number=serial,
        time_created=start,
    )
    when, distance, lap_index, sessions = start, 0.0, 0, []
    for index, leg in enumerate(legs):
        leg_start, leg_distance = when, distance
        samples = leg["seconds"] // RECORD_INTERVAL_S
        for sample in range(samples):
            stamp = leg_start + timedelta(seconds=sample * RECORD_INTERVAL_S)
            distance = leg_distance + leg["speed"] * sample * RECORD_INTERVAL_S
            if distances:
                distance = distances(sample, distance)
            if summary:
                continue
            writer.add(
                "record",
                timestamp=stamp,
                distance=distance,
                enhanced_speed=leg["speed"],
                heart_rate=120 + index * 20,
            )
        when = leg_start + timedelta(seconds=samples * RECORD_INTERVAL_S)
        lap_seconds = leg["seconds"] / leg["laps"]
        for lap in range(leg["laps"]):
            writer.add(
                "lap",
                message_index=lap_index + lap,
                start_time=leg_start + timedelta(seconds=lap * lap_seconds),
                timestamp=leg_start + timedelta(seconds=(lap + 1) * lap_seconds),
                total_timer_time=lap_seconds,
                total_distance=leg["speed"] * lap_seconds,
            )
        writer.add(
            "session",
            message_index=index,
            timestamp=when,
            start_time=leg_start,
            sport=leg["sport"],
            first_lap_index=lap_index,
            num_laps=leg["laps"],
            total_elapsed_time=leg["seconds"],
            total_timer_time=leg["seconds"],
            total_distance=distance - leg_distance,
            enhanced_max_speed=leg.get("max_speed", leg["speed"] * 1.1),
        )
        writer.add(
            "time_in_zone",
            timestamp=when,
            reference_mesg="session",
            reference_index=index,
            time_in_hr_zone=leg["zones"],
        )
        lap_index += leg["laps"]
        sessions.append((leg_start, when))
    writer.add("activity", timestamp=when, num_sessions=len(legs), type="manual")
    path = tmp_path / "Activity" / f"{start:%Y-%m-%d-%H-%M-%S}.fit"
    if summary:
        path = tmp_path / "SUMMARY" / f"{serial or 0}{start:%H%M%S}.FIT"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(writer.build())
    return path


@pytest.fixture
def multisport_db(db, tmp_path):
    assert import_file(db, _activity_file(tmp_path, LEGS)).status == "success"
    return db


def _session_ids(database):
    return [row[0] for row in database.conn.execute("SELECT id FROM session ORDER BY start_time")]


def test_activity_picker_lists_each_leg_of_a_multisport_file(multisport_db):
    picker = _dashboard_variable("activity-summary", "activity")
    for leg, session_id in zip(LEGS, _session_ids(multisport_db), strict=True):
        options = _run(multisport_db, picker, activity_type=leg["sport"])
        assert [row["__value"] for row in options] == [session_id]


def test_activity_summary_panels_show_only_the_selected_leg(multisport_db):
    for leg, session_id in zip(LEGS, _session_ids(multisport_db), strict=True):
        start, end = multisport_db.conn.execute(
            "SELECT start_time, timestamp FROM session WHERE id = ?", (session_id,)
        ).fetchone()
        heart_rate = _rows(
            multisport_db, "activity-summary", "Heart Rate", activity=str(session_id)
        )
        assert len(heart_rate) == leg["seconds"] // RECORD_INTERVAL_S
        assert all(start <= row["time"] < end for row in heart_rate)
        (distance,) = _rows(multisport_db, "activity-summary", "Distance", activity=str(session_id))
        assert distance[0] == pytest.approx(
            (leg["seconds"] - RECORD_INTERVAL_S) * leg["speed"] / 1000
        )
        laps = _rows(multisport_db, "activity-summary", "Lap Splits", activity=str(session_id))
        assert len(laps) == leg["laps"]
        (zones,) = _rows(
            multisport_db, "activity-summary", "Time in HR Zone", activity=str(session_id)
        )
        assert list(zones)[: len(leg["zones"])] == leg["zones"]


RUN = {"sport": "running", "seconds": 1800, "speed": 3.0, "laps": 3, "zones": [600.0, 1200.0]}
WATCH = 1111
OTHER_WATCH = 2222


def _import(database, *paths):
    for path in paths:
        assert import_file(database, path).status == "success"


def _overview_totals(database):
    window = {"__from": "0", "__to": str(2**50)}
    activities = sum(row[1] for row in _rows(database, "overview", "Total Activities", **window))
    distance = sum(row["km"] for row in _rows(database, "overview", "Distance by Sport", **window))
    return activities, distance


def test_a_summary_with_a_full_twin_is_counted_once(db, tmp_path):
    _import(
        db,
        _activity_file(tmp_path, LEGS, serial=WATCH, summary=True),
        _activity_file(tmp_path, LEGS, serial=WATCH),
    )
    sessions = db.conn.execute("SELECT * FROM session_v ORDER BY start_time").fetchall()
    assert [row["sport"] for row in sessions] == [leg["sport"] for leg in LEGS]
    assert all(row["file_id"].startswith("Activity_") for row in sessions)
    assert not any(row["summary_only"] for row in sessions)
    assert [(row["leg_start"], row["leg_end"]) for row in sessions] == [
        (-(2**63), sessions[1]["start_time"]),
        (sessions[1]["start_time"], 2**63 - 1),
    ]
    assert _overview_totals(db)[0] == len(LEGS)
    assert db.conn.execute("SELECT COUNT(*) FROM lap_v").fetchone()[0] == sum(
        leg["laps"] for leg in LEGS
    )
    picker = _dashboard_variable("activity-summary", "activity")
    for leg, session in zip(LEGS, sessions, strict=True):
        options = _run(db, picker, activity_type=leg["sport"])
        assert [row["__value"] for row in options] == [session["id"]]
        laps = _rows(db, "activity-summary", "Lap Splits", activity=str(session["id"]))
        assert len(laps) == leg["laps"]
        (zones,) = _rows(db, "activity-summary", "Time in HR Zone", activity=str(session["id"]))
        assert list(zones)[: len(leg["zones"])] == leg["zones"]


def test_a_summary_without_a_full_twin_is_still_counted(db, tmp_path):
    _import(db, _activity_file(tmp_path, [RUN], serial=WATCH, summary=True))
    ((session_id, summary_only),) = db.conn.execute("SELECT id, summary_only FROM session_v")
    assert summary_only == 1
    activities, distance = _overview_totals(db)
    assert activities == 1
    assert distance == pytest.approx(RUN["seconds"] * RUN["speed"] / 1000, abs=0.1)
    assert db.conn.execute("SELECT COUNT(*) FROM lap_v").fetchone()[0] == RUN["laps"]
    (option,) = _run(
        db, _dashboard_variable("activity-summary", "activity"), activity_type="running"
    )
    assert option["__value"] == session_id
    assert option["__text"].endswith("(summary only)")
    laps = _rows(db, "activity-summary", "Lap Splits", activity=str(session_id))
    assert len(laps) == RUN["laps"]


def test_two_watches_with_the_same_start_time_stay_separate(db, tmp_path):
    _import(
        db,
        _activity_file(tmp_path, [RUN], serial=WATCH),
        _activity_file(tmp_path, [RUN], serial=OTHER_WATCH, summary=True),
    )
    rows = db.conn.execute("SELECT device, summary_only FROM session_v ORDER BY device").fetchall()
    assert [tuple(row) for row in rows] == [(f"garmin {WATCH}", 0), (f"garmin {OTHER_WATCH}", 1)]
    assert _overview_totals(db)[0] == 2


def test_records_splits_count_only_the_leg_of_their_sport(multisport_db):
    for leg in LEGS:
        ((top_speed,),) = _rows(multisport_db, "records", "Top Speed (400 m)", sport=leg["sport"])
        assert top_speed == pytest.approx(leg["speed"] * 3.6)
    ((fastest,),) = _rows(multisport_db, "records", "Fastest 5k")
    assert fastest is None


def test_records_splits_interpolate_the_distance_marks(db, tmp_path):
    run = {"sport": "running", "seconds": 1800, "speed": 3.1, "laps": 1, "zones": [1800.0]}
    assert import_file(db, _activity_file(tmp_path, [run])).status == "success"
    ((fastest,),) = _rows(db, "records", "Fastest 5k")
    assert fastest == pytest.approx(5000 / 3.1, abs=0.01)


def test_records_ignore_a_distance_glitch(db, tmp_path):
    run = {"sport": "running", "seconds": 1800, "speed": 3.1, "laps": 1, "zones": [1800.0]}

    def jump(sample, distance):
        return distance + 300.0 if sample >= 100 else distance

    path = _activity_file(tmp_path, [{**run, "max_speed": 3.3}], distances=jump)
    assert import_file(db, path).status == "success"
    ((top_speed,),) = _rows(db, "records", "Top Speed (400 m)", sport="running")
    assert top_speed == pytest.approx(3.1 * 3.6)

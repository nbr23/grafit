import json
import re
from importlib import resources

import pytest
from fitparse.profile import MESSAGE_TYPES

from grafit.schema import ALL_DEVICES

DASHBOARDS = resources.files("grafit") / "provisioning" / "dashboards"
MACRO = re.compile(r"\$\{?(\w+)\}?")

AGGREGATING_VIEWS = {
    "daily_steps_v",
    "daily_stress_v",
    "daily_resting_hr_v",
    "daily_body_battery_v",
    "sleep_assessment_v",
    "sleep_stage_totals_v",
}
PER_ROW_VIEWS = {"session_v", "nap_event_v", "body_battery_v"}
DEVICE_FILTER = "FROM device_v WHERE '$device' IN ('*', device)"
NIGHT_FILTER = "import_id = (SELECT import_id FROM sleep_assessment_v"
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
        "activity": first(
            "SELECT file_id FROM session_v WHERE sport = 'running' ORDER BY timestamp DESC LIMIT 1"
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
    assert sum(r in MESSAGE_TABLES for r in relations) <= device_v_filters + query.count(
        NIGHT_FILTER
    )

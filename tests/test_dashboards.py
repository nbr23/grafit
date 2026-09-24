import json
import re
from importlib import resources

import pytest

DASHBOARDS = resources.files("grafit") / "provisioning" / "dashboards"
MACRO = re.compile(r"\$\{?(\w+)\}?")


def _panels(dashboard):
    for panel in dashboard.get("panels", []):
        yield panel
        yield from panel.get("panels", []) or []


def _dashboards():
    for path in sorted(DASHBOARDS.iterdir(), key=lambda p: p.name):
        if path.name.endswith(".json"):
            yield path.name.removesuffix(".json"), json.loads(path.read_text(encoding="utf-8"))


def _targets():
    for name, dashboard in _dashboards():
        for panel in _panels(dashboard):
            for target in panel.get("targets") or []:
                if "rawQueryText" in target:
                    label = f"{name}:{panel.get('id')}:{panel.get('title')}:{target.get('refId')}"
                    yield pytest.param(target, id=label)


def _queries():
    for name, dashboard in _dashboards():
        for variable in dashboard.get("templating", {}).get("list", []):
            if variable.get("type") == "query":
                yield pytest.param(variable["query"], id=f"{name}:${variable['name']}")
    for param in _targets():
        (target,) = param.values
        yield pytest.param(target["rawQueryText"], id=param.id)


@pytest.fixture(scope="module")
def variables(demo_db):
    def first(sql):
        return demo_db.conn.execute(sql).fetchone()[0]

    day = first("SELECT MAX(local_day) FROM sleep_assessment_v")
    low, high = demo_db.conn.execute(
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
    }


@pytest.mark.parametrize("query", _queries())
def test_dashboard_query_runs_against_the_demo_database(demo_db, variables, query):
    sql = MACRO.sub(lambda match: variables[match.group(1)], query)
    demo_db.conn.execute(sql).fetchall()


@pytest.mark.parametrize("target", _targets())
def test_query_text_matches_raw_query_text(target):
    assert target["queryText"] == target["rawQueryText"]

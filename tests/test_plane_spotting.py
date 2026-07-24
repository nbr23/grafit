from grafit import plane_spotting
from grafit.importer import import_file


def test_telemetry_split_handles_blanks():
    assert plane_spotting._split_telemetry("106.5/198/-6.2/0727") == (106.5, 198.0, -6.2, "0727")
    assert plane_spotting._split_telemetry("//-6.2/0727") == (None, None, -6.2, "0727")
    assert plane_spotting._split_telemetry("") == (None, None, None, None)
    assert plane_spotting._split_telemetry(None) == (None, None, None, None)


def test_route_split():
    assert plane_spotting._split_route("CDG-EWR") == ("CDG-EWR", "CDG", "EWR")
    assert plane_spotting._split_route("-EWR") == ("-EWR", None, "EWR")
    assert plane_spotting._split_route("LHR") == ("LHR", None, None)
    assert plane_spotting._split_route("") == (None, None, None)
    assert plane_spotting._split_route(None) == (None, None, None)


class _FakeDevField:
    field_type = "devfield"

    def __init__(self, name, value):
        self.name = name
        self.value = value


class _FakeLap:
    def __init__(self, dev):
        self.fields = [_FakeDevField(name, value) for name, value in dev.items()]

    def get_value(self, name):
        return {"message_index": 0, "lap_trigger": "manual"}[name]


def test_zero_sentinels_nulled():
    row = plane_spotting.extract_sighting(
        _FakeLap(
            {
                "icao24": "39d2b2",
                "user_lat": 0.0,
                "user_lon": 0.0,
                "aircraft_lat": 0.0,
                "aircraft_lon": 0.0,
                "distance": 0.0,
                "altitude": 0.0,
            }
        ),
        "hash",
        123,
    )
    assert row["user_lat"] is None and row["user_lon"] is None
    assert row["aircraft_lat"] is None and row["aircraft_lon"] is None
    assert row["distance_km"] is None
    assert row["altitude_m"] is None


def test_zero_on_single_axis_kept():
    row = plane_spotting.extract_sighting(
        _FakeLap({"icao24": "39d2b2", "aircraft_lat": 0.0, "aircraft_lon": 6.5}),
        "hash",
        123,
    )
    assert row["aircraft_lat"] == 0.0
    assert row["aircraft_lon"] == 6.5


def test_import_creates_plane_sightings(db, plane_spotting_fit):
    result = import_file(db, plane_spotting_fit)
    assert result.status == "success"
    assert "plane_sighting" in result.tables_affected

    rows = [dict(r) for r in db.conn.execute("SELECT * FROM plane_sighting ORDER BY message_index")]
    assert len(rows) == 3  # two sightings + the session_end duplicate (dupes kept)

    first = rows[0]
    assert first["callsign"] == "AFR064"
    assert first["icao24"] == "39d2b2"
    assert first["registration"] == "F-HUVS"
    assert first["aircraft_type"] == "A359"
    assert first["category"] == "A5"
    assert (first["dep"], first["arr"]) == ("CDG", "EWR")
    assert first["operator"] == "Air France"
    assert first["owner_country"] == "France"
    assert first["squawk"] == "0727"
    assert abs(first["speed_ms"] - 106.5) < 1e-3
    assert abs(first["track_deg"] - 198.0) < 1e-3
    assert abs(first["vertical_rate_ms"] + 6.2) < 1e-3
    assert abs(first["aircraft_lat"] - 40.7792) < 1e-3
    assert abs(first["aircraft_lon"] + 74.2609) < 1e-3
    assert first["lap_trigger"] == "manual"


def test_view_translates_emitter_category(db, plane_spotting_fit):
    import_file(db, plane_spotting_fit)
    label = db.conn.execute(
        "SELECT emitter_category FROM plane_sighting_v WHERE message_index = 0"
    ).fetchone()[0]
    assert label == "Heavy"


def test_session_end_duplicate_kept(db, plane_spotting_fit):
    import_file(db, plane_spotting_fit)
    triggers = [
        r[0]
        for r in db.conn.execute("SELECT lap_trigger FROM plane_sighting ORDER BY message_index")
    ]
    assert triggers == ["manual", "manual", "session_end"]
    distinct = db.conn.execute("SELECT COUNT(DISTINCT icao24) FROM plane_sighting").fetchone()[0]
    assert distinct == 2


def test_dev_fields_not_in_overflow(db, plane_spotting_fit):
    import_file(db, plane_spotting_fit)
    overflow = db.conn.execute(
        "SELECT COUNT(*) FROM _field_overflow "
        "WHERE field_name IN ('callsign', 'icao24', 'telemetry', 'aircraft_lat')"
    ).fetchone()[0]
    assert overflow == 0


def test_native_lap_rows_preserved(db, plane_spotting_fit):
    import_file(db, plane_spotting_fit)
    assert db.conn.execute("SELECT COUNT(*) FROM lap").fetchone()[0] == 3


def test_view_exposes_file_id(db, plane_spotting_fit):
    import_file(db, plane_spotting_fit)
    file_ids = {r[0] for r in db.conn.execute("SELECT file_id FROM plane_sighting_v")}
    assert file_ids == {"Activity_2026-06-20-21-49-54_20260620"}


def test_force_reimport_replaces_sightings(db, plane_spotting_fit):
    import_file(db, plane_spotting_fit)
    import_file(db, plane_spotting_fit, force=True)
    assert db.conn.execute("SELECT COUNT(*) FROM plane_sighting").fetchone()[0] == 3


def test_heartbeat_field_not_stored(db, plane_spotting_fit):
    import_file(db, plane_spotting_fit)
    active = db.conn.execute(
        "SELECT COUNT(*) FROM _field_overflow WHERE field_name = 'active'"
    ).fetchone()[0]
    assert active == 0  # the RECORD heartbeat must not leak into overflow
    assert db.conn.execute("SELECT COUNT(*) FROM plane_sighting").fetchone()[0] == 3


def test_detection(plane_spotting_fit, plane_spotting_raw_fit, sample_fit):
    assert plane_spotting.is_plane_spotting_file(plane_spotting_fit) is True
    assert plane_spotting.is_plane_spotting_file(plane_spotting_raw_fit) is True
    assert plane_spotting.is_plane_spotting_file(sample_fit) is False


def test_normal_activity_not_misparsed(db, sample_fit):
    result = import_file(db, sample_fit)
    assert result.status == "success"
    assert db.conn.execute("SELECT COUNT(*) FROM plane_sighting").fetchone()[0] == 0


def test_injection_decodes_non_self_describing_file(db, plane_spotting_raw_fit):
    # No developer_data_id / lap field_descriptions — only grafit's injected schema
    # lets these (real-world shape) files decode.
    result = import_file(db, plane_spotting_raw_fit)
    assert result.status == "success"
    rows = [dict(r) for r in db.conn.execute("SELECT * FROM plane_sighting ORDER BY message_index")]
    assert len(rows) == 3
    assert rows[0]["callsign"] == "AFR064"
    assert rows[0]["aircraft_type"] == "A359"
    assert (rows[0]["dep"], rows[0]["arr"]) == ("CDG", "EWR")
    assert abs(rows[0]["aircraft_lat"] - 40.7792) < 1e-3
    assert rows[0]["squawk"] == "0727"
    assert (
        db.conn.execute(
            "SELECT COUNT(*) FROM _field_overflow WHERE field_name = 'active'"
        ).fetchone()[0]
        == 0
    )

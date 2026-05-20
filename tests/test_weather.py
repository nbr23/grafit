import io
import json
import urllib.error
from contextlib import contextmanager
from unittest.mock import patch

from grafit import weather


SAMPLE_PAYLOAD = {
    "hourly": {
        "time": [f"2024-04-19T{h:02d}:00" for h in range(24)],
        "temperature_2m": [float(h) for h in range(24)],
        "apparent_temperature": [float(h) - 1 for h in range(24)],
        "relativehumidity_2m": [50 + h for h in range(24)],
    }
}


def _mock_response(payload, status=200):
    body = json.dumps(payload).encode("utf-8")
    return io.BytesIO(body)


def test_fetch_hourly_parses_payload():
    with patch("urllib.request.urlopen") as m:
        m.return_value.__enter__.return_value = _mock_response(SAMPLE_PAYLOAD)
        rows = weather.fetch_hourly(48.8, 2.3, "2024-04-19")
    assert len(rows) == 24
    assert rows[0]["temperature_c"] == 0.0
    assert rows[5]["temperature_c"] == 5.0
    assert rows[5]["apparent_temperature_c"] == 4.0
    assert rows[5]["relativehumidity_pct"] == 55
    assert rows[0]["hour_timestamp"] % 3600 == 0


def test_fetch_for_session_inserts_rows(db):
    db.conn.execute(
        "INSERT INTO _import_log (file_hash, file_path, file_id, file_dir) "
        "VALUES ('h1', '/x', 'fid', 'dir')"
    )
    db.conn.commit()
    with patch("urllib.request.urlopen") as m:
        m.return_value.__enter__.return_value = _mock_response(SAMPLE_PAYLOAD)
        n = weather.fetch_for_session(db, "h1", 580000000, 27000000, 1713528000)
    assert n == 24
    cnt = db.conn.execute("SELECT COUNT(*) FROM weather_hourly WHERE file_hash='h1'").fetchone()[0]
    assert cnt == 24


def test_fetch_for_session_short_circuits_without_coords(db):
    with patch("urllib.request.urlopen") as m:
        n = weather.fetch_for_session(db, "h1", None, None, 1713528000)
        assert n == 0
        assert m.call_count == 0


def test_fetch_for_session_swallows_url_error(db):
    db.conn.execute(
        "INSERT INTO _import_log (file_hash, file_path, file_id, file_dir) "
        "VALUES ('h2', '/x', 'fid2', 'dir')"
    )
    db.conn.commit()
    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("no network")):
        n = weather.fetch_for_session(db, "h2", 580000000, 27000000, 1713528000)
    assert n == 0
    cnt = db.conn.execute("SELECT COUNT(*) FROM weather_hourly").fetchone()[0]
    assert cnt == 0


def test_fetch_for_session_swallows_rate_limit(db):
    db.conn.execute(
        "INSERT INTO _import_log (file_hash, file_path, file_id, file_dir) "
        "VALUES ('h3', '/x', 'fid3', 'dir')"
    )
    db.conn.commit()
    err = urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
    with patch("urllib.request.urlopen", side_effect=err):
        n = weather.fetch_for_session(db, "h3", 580000000, 27000000, 1713528000)
    assert n == 0


def test_backfill_picks_up_missing_sessions(db):
    for fh, fid in [("a", "fa"), ("b", "fb"), ("c", "fc")]:
        db.conn.execute(
            "INSERT INTO _import_log (file_hash, file_path, file_id, file_dir) "
            "VALUES (?, '/x', ?, 'dir')",
            (fh, fid),
        )
        db.conn.execute(
            "INSERT INTO session (file_hash, timestamp, start_time, "
            "start_position_lat, start_position_long) VALUES (?, ?, ?, ?, ?)",
            (fh, 1713528000, 1713528000, 580000000, 27000000),
        )
    db.conn.commit()

    call_count = {"n": 0}

    @contextmanager
    def _ok_response():
        yield _mock_response(SAMPLE_PAYLOAD)

    def maybe_fail(*a, **kw):
        call_count["n"] += 1
        if call_count["n"] == 2:
            raise urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
        return _ok_response()

    with patch("urllib.request.urlopen", side_effect=maybe_fail):
        fetched, warnings = weather.backfill(db)
    assert fetched == 2
    assert warnings == 1

    hashes_with_weather = {
        r[0] for r in db.conn.execute(
            "SELECT DISTINCT file_hash FROM weather_hourly"
        ).fetchall()
    }
    assert len(hashes_with_weather) == 2

    with patch("urllib.request.urlopen") as m:
        m.return_value.__enter__.return_value = _mock_response(SAMPLE_PAYLOAD)
        fetched2, warnings2 = weather.backfill(db)
    assert fetched2 == 1
    assert warnings2 == 0
    assert db.conn.execute(
        "SELECT COUNT(DISTINCT file_hash) FROM weather_hourly"
    ).fetchone()[0] == 3

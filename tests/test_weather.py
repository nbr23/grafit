import io
import json
import urllib.error
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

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
        rows = weather.fetch_hourly(48.8, 2.3, "2024-04-19", "2024-04-19")
    assert len(rows) == 24
    assert rows[0]["temperature_c"] == 0.0
    assert rows[5]["temperature_c"] == 5.0
    assert rows[5]["apparent_temperature_c"] == 4.0
    assert rows[5]["relativehumidity_pct"] == 55
    assert rows[0]["hour_timestamp"] % 3600 == 0


def test_fetch_hourly_sends_coordinates_at_two_decimals():
    with patch("urllib.request.urlopen") as m:
        m.return_value.__enter__.return_value = _mock_response(SAMPLE_PAYLOAD)
        weather.fetch_hourly(48.8584, 2.2945, "2024-04-19", "2024-04-19")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(m.call_args.args[0]).query)
    assert query["latitude"] == ["48.86"]
    assert query["longitude"] == ["2.29"]


NOON = 1713528000


def _payload(first_hour, hours, temperature=lambda i: float(i)):
    start = datetime.fromisoformat(first_hour)
    times = [(start + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(hours)]
    temps = [temperature(i) for i in range(hours)]
    return {
        "hourly": {
            "time": times,
            "temperature_2m": temps,
            "apparent_temperature": temps,
            "relativehumidity_2m": temps,
        }
    }


@contextmanager
def _response(payload):
    yield _mock_response(payload)


def _rate_limit(retry_after=None):
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return urllib.error.HTTPError("u", 429, "Too Many Requests", headers, None)


def _log_file(db, name):
    return db.conn.execute(
        "INSERT INTO _import_log (file_hash, file_path, file_id, file_dir) "
        "VALUES (?, '/x', ?, 'dir') RETURNING id",
        (f"hash-{name}", name),
    ).fetchone()[0]


def _add_session(db, name, start=NOON, elapsed=1800):
    import_id = _log_file(db, name)
    db.conn.execute(
        "INSERT INTO session (import_id, timestamp, start_time, total_elapsed_time, "
        "start_position_lat, start_position_long) VALUES (?, ?, ?, ?, ?, ?)",
        (import_id, start + elapsed, start, elapsed, 580000000, 27000000),
    )
    db.conn.commit()
    return import_id


def _missing(db):
    return {row["file_id"] for row in weather.sessions_missing_weather(db)}


def test_fetch_for_session_inserts_rows(db):
    h1 = _log_file(db, "h1")
    with patch("urllib.request.urlopen") as m:
        m.return_value.__enter__.return_value = _mock_response(SAMPLE_PAYLOAD)
        n = weather.fetch_for_session(db, h1, "h1", 580000000, 27000000, NOON, NOON + 1800)
    assert n == 24
    cnt = db.conn.execute(
        "SELECT COUNT(*) FROM weather_hourly WHERE import_id = ?", (h1,)
    ).fetchone()[0]
    assert cnt == 24


def test_fetch_for_session_short_circuits_without_coords(db):
    with patch("urllib.request.urlopen") as m:
        n = weather.fetch_for_session(db, 1, "h1", None, None, NOON, NOON + 1800)
        assert n == 0
        assert m.call_count == 0


def test_fetch_for_session_reports_an_unreachable_api(db):
    h2 = _log_file(db, "h2")
    with (
        patch("urllib.request.urlopen", side_effect=urllib.error.URLError("no network")),
        pytest.raises(weather.Unreachable),
    ):
        weather.fetch_for_session(db, h2, "h2", 580000000, 27000000, NOON, NOON + 1800)
    cnt = db.conn.execute("SELECT COUNT(*) FROM weather_hourly").fetchone()[0]
    assert cnt == 0


def test_session_across_utc_midnight_fetches_both_days(db):
    start = int(datetime.fromisoformat("2024-04-19T23:00:00+00:00").timestamp())
    late = _add_session(db, "late", start=start, elapsed=7200)
    urls = []

    def respond(url, **kw):
        urls.append(url)
        return _response(_payload("2024-04-19T00:00", 48))

    with patch("urllib.request.urlopen", side_effect=respond):
        weather.backfill(db)

    params = urllib.parse.parse_qs(urllib.parse.urlparse(urls[0]).query)
    assert params["start_date"] == ["2024-04-19"]
    assert params["end_date"] == ["2024-04-20"]
    stored = {
        r[0]
        for r in db.conn.execute(
            "SELECT hour_timestamp FROM weather_hourly WHERE import_id = ?", (late,)
        ).fetchall()
    }
    assert {start, start + 3600} <= stored
    assert _missing(db) == set()


def test_null_readings_are_not_stored_and_retried(db):
    _add_session(db, "recent")
    with patch("urllib.request.urlopen") as m:
        m.return_value.__enter__.return_value = _mock_response(
            _payload("2024-04-19T00:00", 24, temperature=lambda i: None)
        )
        fetched, warnings = weather.backfill(db)
    assert (fetched, warnings) == (0, 1)
    assert db.conn.execute("SELECT COUNT(*) FROM weather_hourly").fetchone()[0] == 0
    assert _missing(db) == {"recent"}


def test_stored_null_rows_are_refetched_and_overwritten(db):
    stale = _add_session(db, "stale")
    db.conn.execute(
        "INSERT INTO weather_hourly (import_id, hour_timestamp) VALUES (?, ?)", (stale, NOON)
    )
    db.conn.commit()
    assert _missing(db) == {"stale"}

    with patch("urllib.request.urlopen") as m:
        m.return_value.__enter__.return_value = _mock_response(SAMPLE_PAYLOAD)
        fetched, _ = weather.backfill(db)
    assert fetched == 1
    assert _missing(db) == set()
    assert (
        db.conn.execute(
            "SELECT temperature_c FROM weather_hourly WHERE import_id = ? "
            "AND hour_timestamp = ?",
            (stale, NOON),
        ).fetchone()[0]
        == 12.0
    )


def test_partially_covered_session_is_missing(db):
    partial = _add_session(db, "partial", elapsed=2 * 3600)
    db.conn.execute(
        "INSERT INTO weather_hourly (import_id, hour_timestamp, temperature_c) "
        "VALUES (?, ?, 10.0)",
        (partial, NOON),
    )
    db.conn.commit()
    assert _missing(db) == {"partial"}

    db.conn.execute(
        "INSERT INTO weather_hourly (import_id, hour_timestamp, temperature_c) "
        "VALUES (?, ?, 11.0)",
        (partial, NOON + 3600),
    )
    db.conn.commit()
    assert _missing(db) == set()


def test_rate_limit_backs_off_then_succeeds():
    responses = iter([_rate_limit(), _response(SAMPLE_PAYLOAD)])

    def respond(*a, **kw):
        r = next(responses)
        if isinstance(r, Exception):
            raise r
        return r

    with (
        patch("urllib.request.urlopen", side_effect=respond),
        patch("grafit.weather.time.sleep") as sleep,
    ):
        rows = weather.fetch_hourly(48.8, 2.3, "2024-04-19", "2024-04-19")
    assert len(rows) == 24
    sleep.assert_called_once_with(weather.RATE_LIMIT_BACKOFF_SECONDS)


def test_rate_limit_honours_retry_after():
    with (
        patch("urllib.request.urlopen", side_effect=_rate_limit("7")),
        patch("grafit.weather.time.sleep") as sleep,
    ):
        try:
            weather.fetch_hourly(48.8, 2.3, "2024-04-19", "2024-04-19")
        except weather.RateLimited:
            pass
        else:
            raise AssertionError("expected RateLimited")
    assert [c.args[0] for c in sleep.call_args_list] == [7] * weather.RATE_LIMIT_RETRIES


def test_backfill_stops_on_persistent_rate_limit(db):
    for fh in ("a", "b", "c"):
        _add_session(db, fh)

    with (
        patch("urllib.request.urlopen", side_effect=_rate_limit()) as m,
        patch("grafit.weather.time.sleep"),
    ):
        fetched, warnings = weather.backfill(db)
    assert (fetched, warnings) == (0, 3)
    assert m.call_count == weather.RATE_LIMIT_RETRIES + 1
    assert db.conn.execute("SELECT COUNT(*) FROM weather_hourly").fetchone()[0] == 0

    with patch("urllib.request.urlopen", side_effect=lambda *a, **kw: _response(SAMPLE_PAYLOAD)):
        fetched2, warnings2 = weather.backfill(db)
    assert (fetched2, warnings2) == (3, 0)
    assert _missing(db) == set()


def test_session_v_ignores_null_hours(db):
    gap = _add_session(db, "gap", elapsed=2 * 3600)
    db.conn.executemany(
        "INSERT INTO weather_hourly (import_id, hour_timestamp, temperature_c) VALUES (?, ?, ?)",
        [(gap, NOON, 20.0), (gap, NOON + 3600, None)],
    )
    db.conn.commit()
    temp = db.conn.execute(
        "SELECT weather_temperature_c FROM session_v WHERE import_id = ?", (gap,)
    ).fetchone()[0]
    assert temp == 20.0


def _empty_archive():
    return patch(
        "urllib.request.urlopen",
        side_effect=lambda *a, **kw: _response(
            _payload("2024-04-19T00:00", 24, temperature=lambda i: None)
        ),
    )


def _attempts(db):
    rows = db.conn.execute("SELECT import_id, attempts FROM _weather_attempt ORDER BY import_id")
    return [tuple(row) for row in rows]


def test_backfill_requests_at_most_the_per_run_cap_newest_first(db, capsys):
    ids = [_add_session(db, f"s{i}", start=NOON + i * 86400) for i in range(5)]
    with _empty_archive() as m:
        weather.backfill(db, limit=2, now=NOON)
    assert m.call_count == 2
    assert _attempts(db) == [(ids[3], 1), (ids[4], 1)]
    assert "3 session(s) over the per-run cap of 2" in capsys.readouterr().out

    with _empty_archive() as m:
        weather.backfill(db, limit=2, now=NOON)
    assert m.call_count == 2
    assert {i for i, _ in _attempts(db)} == set(ids[1:])


def test_backfill_waits_longer_after_each_unanswered_try(db, capsys):
    session = _add_session(db, "recent")
    with _empty_archive() as m:
        weather.backfill(db, now=NOON)
        weather.backfill(db, now=NOON + 3600)
        assert m.call_count == 1
        assert "1 session(s) waiting to retry" in capsys.readouterr().out
        weather.backfill(db, now=NOON + 2 * 3600)
        weather.backfill(db, now=NOON + 5 * 3600)
        assert m.call_count == 2
        weather.backfill(db, now=NOON + 6 * 3600)
    assert m.call_count == 3
    assert _attempts(db) == [(session, 3)]


def test_backfill_gives_up_after_max_attempts_until_forced(db, capsys):
    session = _add_session(db, "never")
    db.conn.execute(
        "INSERT INTO _weather_attempt VALUES (?, ?, ?)", (session, weather.MAX_ATTEMPTS, 0)
    )
    db.conn.commit()
    with _empty_archive() as m:
        weather.backfill(db, now=NOON + 365 * 86400)
    assert m.call_count == 0
    assert f"given up after {weather.MAX_ATTEMPTS} tries" in capsys.readouterr().out

    with patch("urllib.request.urlopen", side_effect=lambda *a, **kw: _response(SAMPLE_PAYLOAD)):
        fetched, _ = weather.backfill(db, force=True, now=NOON)
    assert fetched == 1
    assert _attempts(db) == [(session, 1)]


def test_an_unreachable_api_stops_the_run_without_using_up_attempts(db):
    for name in ("a", "b", "c"):
        _add_session(db, name)
    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("offline")) as m:
        fetched, warnings = weather.backfill(db, now=NOON)
    assert (fetched, warnings) == (0, 3)
    assert m.call_count == 1
    assert _attempts(db) == []


def test_backfill_without_a_cap_requests_every_due_session(db):
    for i in range(3):
        _add_session(db, f"s{i}")
    with _empty_archive() as m:
        weather.backfill(db, limit=0, now=NOON)
    assert m.call_count == 3

import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

import fitparse
import pytest
from fitparse.profile import FIELD_TYPE_TIMESTAMP, MESSAGE_TYPES
from fitparse.records import Crc, FieldData, MessageType

from grafit import importer, monitoring, package_version, plane_spotting
from grafit.db import Database, RestoreError
from grafit.decode import convert_value
from grafit.demo.fitwrite import FIT_EPOCH, FitWriter, timestamp_16
from grafit.demo.generate import FILE_TYPE_LOCATIONS
from grafit.importer import (
    _generate_file_id,
    file_hash,
    import_directory,
    import_file,
)
from grafit.schema import schema_fingerprint

T0 = datetime(2026, 3, 17, 4, 0, tzinfo=UTC)


def _write(path, writer):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(writer.build())
    return path


def _write_monitor(path, start, samples, every=timedelta(minutes=1), serial_number=None):
    writer = FitWriter()
    writer.add(
        "file_id",
        type="monitoring_b",
        manufacturer="garmin",
        serial_number=serial_number,
        time_created=start,
    )
    writer.add("monitoring_info", timestamp=start, local_timestamp=start - timedelta(hours=4))
    for sample in range(1, samples + 1):
        when = start + sample * every
        writer.add("monitoring", timestamp_16=timestamp_16(when), heart_rate=60 + sample % 5)
    return _write(path, writer)


def _write_locations(path, names):
    writer = FitWriter()
    writer.add("file_id", type=FILE_TYPE_LOCATIONS, manufacturer="garmin", time_created=T0)
    for name in names:
        writer.add("location", name=name)
    return _write(path, writer)


def _logs(db):
    archived = "_superseded_import_log"
    union = f" UNION ALL SELECT id, file_hash FROM {archived}" if db.table_columns(archived) else ""
    return f"(SELECT id, file_hash FROM _import_log{union})"


def _key(db, fhash):
    row = db.conn.execute(f"SELECT id FROM {_logs(db)} WHERE file_hash = ?", (fhash,)).fetchone()
    return None if row is None else row[0]


def _count(db, table):
    key = "import_id" if "import_id" in db.table_columns(table) else "id"
    rows = db.conn.execute(
        f'SELECT f.file_hash, COUNT(*) FROM "{table}" t'
        f" LEFT JOIN {_logs(db)} f ON f.id = t.{key} GROUP BY t.{key}"
    )
    return {row[0]: row[1] for row in rows}


def _logged(db, path):
    rows = db.conn.execute(
        "SELECT file_hash, status FROM _import_log WHERE file_path = ? ORDER BY id", (str(path),)
    )
    return [tuple(row) for row in rows]


def _archive_tables(db):
    rows = db.conn.execute(
        "SELECT name FROM sqlite_master WHERE name LIKE '\\_superseded\\_%' ESCAPE '\\'"
    )
    return {row["name"] for row in rows}


def test_convert_value_naive_datetime_is_utc():
    assert convert_value(datetime(2024, 1, 4, 13, 20, 43)) == 1704374443


def test_convert_value_aware_datetime():
    aware = datetime(2024, 1, 4, 13, 20, 43, tzinfo=UTC)
    assert convert_value(aware) == 1704374443


def test_convert_value_stores_arrays_as_json_with_null_for_invalid_elements():
    assert convert_value((1, None, 2.5)) == "[1,null,2.5]"
    assert convert_value(("walking", "running")) == '["walking","running"]'
    assert (
        convert_value((datetime(2024, 1, 4, 13, 20, 43, tzinfo=UTC), None)) == "[1704374443,null]"
    )


def test_convert_value_treats_an_array_with_no_valid_element_as_missing():
    assert convert_value((None, None, None)) is None


def test_file_hash_deterministic(sample_fit):
    h1 = file_hash(sample_fit)
    h2 = file_hash(sample_fit)
    assert h1 == h2
    assert len(h1) == 64


def test_generate_file_id():
    p = Path("/data/Activity/2024-01-04-13-20-43.fit")
    fid = _generate_file_id(p)
    assert "Activity" in fid
    assert "20240104" in fid


def test_import_single_file(db, sample_fit):
    result = import_file(db, sample_fit)
    assert result.status == "success"
    assert result.message_count > 0
    assert len(result.tables_affected) > 0


def test_import_deduplication(db, sample_fit):
    r1 = import_file(db, sample_fit)
    assert r1.status == "success"
    r2 = import_file(db, sample_fit)
    assert r2.status == "skipped"


def test_import_force(db, sample_fit):
    r1 = import_file(db, sample_fit)
    assert r1.status == "success"
    count1 = r1.message_count
    r2 = import_file(db, sample_fit, force=True)
    assert r2.status == "success"
    assert r2.message_count == count1


def test_an_import_records_its_provenance(db, sample_fit):
    result = import_file(db, sample_fit)

    logged = db.conn.execute(
        "SELECT grafit_version, fitparse_version, schema_fingerprint, undecoded"
        " FROM _import_log WHERE file_hash = ?",
        (result.file_hash,),
    ).fetchone()
    assert logged["grafit_version"] == package_version("grafit")
    assert logged["fitparse_version"] == package_version("python-fitparse")
    assert logged["schema_fingerprint"] == schema_fingerprint()

    raw = db.conn.execute(
        "SELECT DISTINCT mesg_num FROM _raw_message WHERE import_id = ? ORDER BY 1",
        (result.import_id,),
    )
    mesg_nums = {mt.name: num for num, mt in MESSAGE_TYPES.items()}
    fields = {}
    for table in result.tables_affected:
        keys = db.conn.execute(
            f'SELECT DISTINCT e.key FROM "{table}" t, json_each(t._extra) e'
            " WHERE t.import_id = ?",
            (result.import_id,),
        )
        for (key,) in keys:
            if key.isdigit():
                fields.setdefault(str(mesg_nums[table]), []).append(int(key))
    undecoded = json.loads(logged["undecoded"])
    assert undecoded["messages"] == [row[0] for row in raw]
    assert undecoded["fields"] == {m: sorted(nums) for m, nums in fields.items()}
    assert undecoded["messages"] and undecoded["fields"]
    assert db.stale_imports() == {}


def _hide_field(monkeypatch, mesg_num, def_num):
    message = MESSAGE_TYPES[mesg_num]
    fields = {num: f for num, f in message.fields.items() if num != def_num}
    reduced = MessageType(name=message.name, mesg_num=mesg_num, fields=fields)
    monkeypatch.setitem(MESSAGE_TYPES, mesg_num, reduced)


def _hide_hrv(monkeypatch):
    monkeypatch.delitem(MESSAGE_TYPES, 78)


@pytest.mark.parametrize(
    "hide, add_affected, decoded",
    [
        pytest.param(
            lambda monkeypatch: _hide_field(monkeypatch, 20, 6),
            lambda w: w.add("record", timestamp=T0, speed=2.5),
            ("SELECT enhanced_speed FROM record WHERE import_id = ?", 2.5),
            id="field-with-components",
        ),
        pytest.param(
            lambda monkeypatch: monkeypatch.delitem(MESSAGE_TYPES, 21),
            lambda w: w.add("event", timestamp=T0, event="timer", event_type="start"),
            ("SELECT event_type FROM event WHERE import_id = ?", "start"),
            id="message-with-components",
        ),
    ],
)
def test_a_profile_that_documents_more_makes_only_the_affected_files_stale(
    tmp_path, monkeypatch, hide, add_affected, decoded
):
    affected, unaffected = FitWriter(), FitWriter()
    for writer in (affected, unaffected):
        writer.add("file_id", type="activity", manufacturer="garmin", time_created=T0)
    add_affected(affected)
    unaffected.add("record", timestamp=T0, cadence=80)
    source = tmp_path / "Activity"
    affected_path = _write(source / "a.fit", affected)
    _write(source / "b.fit", unaffected)

    with Database(tmp_path / "evolving.db") as db:
        hide(monkeypatch)
        db.init_schema()
        assert import_directory(db, source).files_imported == 2
        assert db.stale_imports() == {}

        monkeypatch.undo()
        db.init_schema()
        affected_hash = file_hash(affected_path)
        assert db.stale_imports() == {affected_hash: {"profile"}}

        result = import_directory(db, source, reimport=frozenset(db.stale_imports()))

        assert [r.status for r in result.results] == ["success", "skipped"]
        sql, value = decoded
        affected_key = _key(db, affected_hash)
        assert db.conn.execute(sql, (affected_key,)).fetchone()[0] == value
        assert not db.conn.execute(
            "SELECT 1 FROM record WHERE import_id = ? AND _extra IS NOT NULL", (affected_key,)
        ).fetchone()
        assert _count(db, "_raw_message").get(affected_hash) is None
        assert db.stale_imports() == {}


def _activity_bytes(records):
    writer = FitWriter()
    writer.add("file_id", type="activity", manufacturer="garmin", time_created=T0)
    for n in range(records):
        writer.add("record", timestamp=T0 + timedelta(seconds=n), heart_rate=120 + n)
    return writer.build()


def _records(db, fhash):
    rows = db.conn.execute(
        "SELECT timestamp, heart_rate FROM record WHERE import_id = ? ORDER BY timestamp",
        (_key(db, fhash),),
    )
    return [tuple(row) for row in rows]


def test_a_file_missing_its_crc_keeps_every_message(db, tmp_path):
    path = tmp_path / "Activity" / "a.fit"
    path.parent.mkdir()
    path.write_bytes(_activity_bytes(5)[:-2])

    result = import_file(db, path)

    assert result.status == "partial"
    assert "Tried to read" in result.error_message
    assert len(_records(db, result.file_hash)) == 5
    logged = db.conn.execute(
        "SELECT status, error_message, file_id FROM _import_log WHERE file_hash = ?",
        (result.file_hash,),
    ).fetchone()
    assert tuple(logged) == ("partial", result.error_message, "Activity_a")
    assert import_file(db, path).status == "skipped"
    assert import_file(db, path, force=True).status == "partial"
    assert len(_records(db, result.file_hash)) == 5


def test_a_message_cut_off_by_the_truncation_is_dropped(db, tmp_path):
    path = tmp_path / "Activity" / "a.fit"
    path.parent.mkdir()
    path.write_bytes(_activity_bytes(5)[:-3])

    result = import_file(db, path)

    assert result.status == "partial"
    records = _records(db, result.file_hash)
    assert len(records) == 4
    assert all(None not in row for row in records)


def test_a_file_cut_inside_its_header_stores_nothing(db, tmp_path):
    path = tmp_path / "Activity" / "a.fit"
    path.parent.mkdir()
    path.write_bytes(_activity_bytes(5)[:10])

    result = import_file(db, path)

    assert result.status == "error"
    assert _count(db, "record") == {}


def test_a_file_cut_before_its_first_complete_message_stores_nothing(db, tmp_path):
    path = tmp_path / "Activity" / "a.fit"
    path.parent.mkdir()
    path.write_bytes(_activity_bytes(5)[:16])

    result = import_file(db, path)

    assert result.status == "error"
    assert "Tried to read" in result.error_message
    assert _count(db, "file_id") == {}


def test_a_partial_import_is_counted_as_imported(db, tmp_path):
    source = tmp_path / "Activity"
    source.mkdir()
    (source / "a.fit").write_bytes(_activity_bytes(5)[:-2])
    (source / "b.fit").write_bytes(_activity_bytes(3))

    result = import_directory(db, source)

    assert (result.files_imported, result.files_partial, result.files_failed) == (2, 1, 0)
    assert result.total_messages == 1 + 5 + 1 + 3


def _monitoring_timestamps(db):
    rows = db.conn.execute("SELECT timestamp FROM monitoring ORDER BY timestamp")
    return [row[0] for row in rows]


def test_a_truncated_newer_version_keeps_the_older_versions_tail_live(db, tmp_path):
    path = _write_monitor(tmp_path / "Monitor" / "M1.FIT", T0, 10)
    complete = path.read_bytes()
    older = import_file(db, path)
    sample_times = _monitoring_timestamps(db)

    longer = _write_monitor(tmp_path / "longer.FIT", T0, 30).read_bytes()
    path.write_bytes(longer[: len(complete) - 2 - 4 * 5 - 1])
    cut = import_file(db, path)

    assert cut.status == "partial"
    assert _monitoring_timestamps(db) == sample_times
    assert set(_count(db, "monitoring")) == {cut.file_hash}
    covered = _count(db, "_superseded_monitoring")[older.file_hash]
    assert 0 < covered < 10

    path.write_bytes(longer)
    whole = import_file(db, path)

    assert whole.status == "success"
    live = _monitoring_timestamps(db)
    assert len(live) == len(set(live)) == 30
    assert live[:10] == sample_times
    assert set(_count(db, "monitoring")) == {whole.file_hash}


def test_import_nonexistent_file(db):
    result = import_file(db, "/nonexistent/file.fit")
    assert result.status == "error"


def test_import_stores_correct_types(db, sample_fit):
    import_file(db, sample_fit)
    cursor = db.conn.execute(
        "SELECT timestamp, position_lat, heart_rate, enhanced_speed "
        "FROM record WHERE position_lat IS NOT NULL LIMIT 1"
    )
    row = cursor.fetchone()
    assert row is not None
    assert isinstance(row["timestamp"], int)
    assert isinstance(row["position_lat"], int)
    assert isinstance(row["heart_rate"], int)
    assert isinstance(row["enhanced_speed"], float)


def test_import_session_data(db, sample_fit):
    import_file(db, sample_fit)
    cursor = db.conn.execute("SELECT sport, import_id FROM session LIMIT 1")
    row = cursor.fetchone()
    assert row is not None
    assert row["sport"] is not None


def test_import_directory(db, sample_fit):
    result = import_directory(db, sample_fit.parent, recursive=False)
    assert result.files_processed > 0
    assert result.files_imported > 0


def test_import_directory_skips_hidden_paths(db, sample_fit):
    (sample_fit.parent / f"._{sample_fit.name}").write_bytes(b"\x00\x05\x16\x07Mac OS X")
    hidden = sample_fit.parent.parent / ".Trashes" / "copy.fit"
    hidden.parent.mkdir()
    hidden.write_bytes(sample_fit.read_bytes())

    result = import_directory(db, sample_fit.parent.parent)

    assert result.files_processed == 1
    assert result.files_failed == 0
    assert [r.file_path for r in result.results] == [str(sample_fit)]


def test_import_directory_under_a_hidden_root(db, sample_fit, tmp_path):
    root = tmp_path / ".mnt" / "GARMIN"
    root.mkdir(parents=True)
    (root / sample_fit.name).write_bytes(sample_fit.read_bytes())

    assert import_directory(db, root).files_imported == 1


def test_views_after_import(db, sample_fit):
    import_file(db, sample_fit)
    cursor = db.conn.execute("SELECT file_id, sport FROM session_v LIMIT 1")
    row = cursor.fetchone()
    assert row is not None
    assert row["file_id"] is not None

    cursor = db.conn.execute("SELECT file_id FROM record_v LIMIT 1")
    row = cursor.fetchone()
    assert row is not None


def test_append_grown_file_replaces_its_previous_import(db, tmp_path):
    path = tmp_path / "Monitor" / "M1.FIT"
    first = import_file(db, _write_monitor(path, T0, 5))
    second = import_file(db, _write_monitor(path, T0, 10))

    assert _logged(db, path) == [(second.file_hash, "success")]
    assert _count(db, "monitoring") == {second.file_hash: 10}
    assert _count(db, "_superseded_monitoring") == {first.file_hash: 5}


def _source_paths(db):
    rows = db.conn.execute("SELECT file_hash, source_path FROM _import_log ORDER BY id")
    return [tuple(row) for row in rows]


def test_a_grown_file_seen_through_another_mount_replaces_its_previous_import(db, tmp_path):
    _write_monitor(tmp_path / "host" / "GARMIN" / "Monitor" / "M1.FIT", T0, 5)
    _write_monitor(tmp_path / "garmin" / "Monitor" / "M1.FIT", T0, 10)
    first = import_directory(db, tmp_path / "host" / "GARMIN").results[0]
    second = import_directory(db, tmp_path / "garmin").results[0]

    assert _source_paths(db) == [(second.file_hash, "Monitor/M1.FIT")]
    assert _count(db, "monitoring") == {second.file_hash: 10}
    assert _count(db, "_superseded_monitoring") == {first.file_hash: 5}


@pytest.mark.parametrize("first_root, second_root", [("Monitor", "."), (".", "Monitor")])
def test_a_directory_and_its_parent_name_the_same_file(db, tmp_path, first_root, second_root):
    path = _write_monitor(tmp_path / "GARMIN" / "Monitor" / "M1.FIT", T0, 5)
    first = import_directory(db, tmp_path / "GARMIN" / first_root).results[0]
    _write_monitor(path, T0, 10)
    second = import_directory(db, tmp_path / "GARMIN" / second_root).results[0]

    assert [h for h, _ in _source_paths(db)] == [second.file_hash]
    assert _count(db, "_superseded_monitoring") == {first.file_hash: 5}


def test_a_file_passed_on_its_own_is_named_by_its_type_directory(db, tmp_path):
    result = import_file(db, _write_monitor(tmp_path / "GARMIN" / "Monitor" / "M1.FIT", T0, 5))
    assert _source_paths(db) == [(result.file_hash, "Monitor/M1.FIT")]


def test_a_version_logged_before_source_paths_matches_by_its_stored_path(db, tmp_path):
    old = tmp_path / "old-mount" / "Monitor" / "M1.FIT"
    first = import_file(db, _write_monitor(old, T0, 5))
    db.conn.execute("UPDATE _import_log SET source_path = NULL")
    db.conn.commit()

    second = import_file(db, _write_monitor(tmp_path / "garmin" / "Monitor" / "M1.FIT", T0, 10))

    assert [h for h, _ in _source_paths(db)] == [second.file_hash]
    assert _count(db, "_superseded_monitoring") == {first.file_hash: 5}


def _write_watch_locations(path, serial_number, names):
    writer = FitWriter()
    writer.add(
        "file_id",
        type=FILE_TYPE_LOCATIONS,
        manufacturer="garmin",
        serial_number=serial_number,
        time_created=T0,
    )
    for name in names:
        writer.add("location", name=name)
    return _write(path, writer)


def test_another_watchs_file_under_the_same_name_is_not_superseded(db, tmp_path):
    fenix = _write_watch_locations(tmp_path / "fenix" / "Location" / "Lctns.fit", 111, ["Home"])
    fr245 = _write_watch_locations(tmp_path / "fr245" / "Location" / "Lctns.fit", 222, ["Work"])
    import_directory(db, fenix.parent)
    import_directory(db, fr245.parent)

    names = db.conn.execute("SELECT name FROM location ORDER BY name").fetchall()
    assert [row[0] for row in names] == ["Home", "Work"]
    assert "_superseded_location" not in _archive_tables(db)


FENIX, FR970 = 111, 222


def _swap_watches(db, tmp_path, between=True):
    path = tmp_path / "Monitor" / "MBQ00000.FIT"
    fenix = import_file(db, _write_monitor(path, T0, 5, serial_number=FENIX))
    if between:
        other = tmp_path / "Monitor" / "MBR00000.FIT"
        import_file(db, _write_monitor(other, T0 + timedelta(days=1), 2, serial_number=FENIX))
    later = T0 + timedelta(days=730)
    fr970 = import_file(db, _write_monitor(path, later, 3, serial_number=FR970))
    return path, fenix, fr970


def _monitoring_of(db, *versions):
    counts = _count(db, "monitoring")
    return [counts.get(version.file_hash, 0) for version in versions]


def test_two_watches_writing_one_path_both_stay_live(db, tmp_path):
    path, fenix, fr970 = _swap_watches(db, tmp_path)

    assert db.supersede_stale_imports() == (0, 0, 0)

    assert _logged(db, path) == [(fenix.file_hash, "success"), (fr970.file_hash, "success")]
    assert _monitoring_of(db, fenix, fr970) == [5, 3]


def test_a_version_another_watch_replaced_comes_back_with_its_folded_rows(db, tmp_path):
    path, fenix, fr970 = _swap_watches(db, tmp_path)
    before = _live_rows(db)
    db.supersede(fenix.import_id, fr970.import_id)
    db.conn.commit()
    assert _monitoring_of(db, fenix, fr970) == [0, 5 + 3]
    [listed] = db.archived_imports()
    assert listed["live"] == []

    assert db.restore_cross_device_supersedes() == (1, 5 + 1)

    assert _live_rows(db) == before
    assert _logged(db, path) == [(fenix.file_hash, "success"), (fr970.file_hash, "success")]
    assert db.archived_imports() == []
    assert db.restore_cross_device_supersedes() == (0, 0)
    assert db.supersede_stale_imports() == (0, 0, 0)


def test_folded_rows_stay_when_their_ids_run_straight_into_the_other_watchs(db, tmp_path):
    path, fenix, fr970 = _swap_watches(db, tmp_path, between=False)
    db.supersede(fenix.import_id, fr970.import_id)
    db.conn.commit()

    assert db.restore_cross_device_supersedes() == (1, 0)

    assert _logged(db, path) == [(fenix.file_hash, "success"), (fr970.file_hash, "success")]
    assert _monitoring_of(db, fenix, fr970) == [0, 5 + 3]


def test_folded_rows_stay_when_the_other_watch_has_rotated_the_file(db, tmp_path, caplog):
    path, fenix, fr970 = _swap_watches(db, tmp_path)
    db.supersede(fenix.import_id, fr970.import_id)
    db.conn.commit()
    later = T0 + timedelta(days=731)
    newer = import_file(db, _write_monitor(path, later, 3, serial_number=FR970))

    assert db.restore_cross_device_supersedes() == (1, 0)

    assert "stay there" in caplog.text
    assert _logged(db, path) == [(fenix.file_hash, "success"), (newer.file_hash, "success")]
    assert _monitoring_of(db, fenix, newer) == [0, 5 + 3 + 3]


def _archived_log(db):
    rows = db.conn.execute("SELECT file_hash, status FROM _superseded_import_log ORDER BY id")
    return [tuple(row) for row in rows]


def _no_decoding(monkeypatch):
    def decode(path):
        raise AssertionError(f"decoded {path}")

    monkeypatch.setattr(importer, "_decode", decode)


def test_an_older_copy_is_archived_on_arrival(db, tmp_path, monkeypatch):
    path = tmp_path / "Monitor" / "M1.FIT"
    newer = import_file(db, _write_monitor(path, T0, 10))
    older = import_directory(db, _write_monitor(path, T0, 5).parent)

    assert older.files_outdated == 1
    assert older.files_imported == older.files_failed == 0
    outdated = older.results[0]
    assert outdated.status == "outdated"
    assert _logged(db, path) == [(newer.file_hash, "success")]
    assert _count(db, "monitoring") == {newer.file_hash: 10}
    assert _count(db, "_superseded_monitoring") == {outdated.file_hash: 5}
    assert _archived_log(db) == [(outdated.file_hash, "outdated")]

    _no_decoding(monkeypatch)
    assert import_directory(db, path.parent, force=True).files_skipped == 1
    assert _count(db, "monitoring") == {newer.file_hash: 10}


def test_a_superseded_version_reappearing_is_skipped_even_with_force(db, tmp_path, monkeypatch):
    path = tmp_path / "Monitor" / "M1.FIT"
    first = import_file(db, _write_monitor(path, T0, 5))
    second = import_file(db, _write_monitor(path, T0, 10))

    _no_decoding(monkeypatch)
    again = import_file(db, _write_monitor(path, T0, 5), force=True)

    assert again.status == "skipped"
    assert again.file_hash == first.file_hash
    assert _count(db, "monitoring") == {second.file_hash: 10}
    assert _archived_log(db) == [(first.file_hash, "success")]


def test_a_copy_ending_with_the_live_version_still_replaces_it(db, tmp_path):
    path = tmp_path / "Monitor" / "M1.FIT"
    first = import_file(db, _write_monitor(path, T0, 10))
    second = import_file(db, _write_monitor(path, T0, 5, every=timedelta(minutes=2)))

    assert second.status == "success"
    assert _count(db, "monitoring") == {second.file_hash: 5}
    assert _count(db, "_superseded_monitoring") == {first.file_hash: 10}


def test_rows_the_new_version_no_longer_holds_stay_live(db, tmp_path):
    path = tmp_path / "Monitor" / "M1.FIT"
    first = import_file(db, _write_monitor(path, T0, 5))
    second = import_file(db, _write_monitor(path, T0 + timedelta(days=1), 5))

    assert _logged(db, path) == [(second.file_hash, "success")]
    assert _count(db, "monitoring") == {second.file_hash: 10}
    assert _count(db, "monitoring_info") == {second.file_hash: 2}
    assert _count(db, "_superseded_file_id") == {first.file_hash: 1}


def test_rows_that_changed_within_the_new_versions_span_are_archived(db, tmp_path):
    path = tmp_path / "Monitor" / "M1.FIT"
    first = import_file(db, _write_monitor(path, T0, 5))
    second = import_file(db, _write_monitor(path, T0, 5, every=timedelta(minutes=2)))

    assert _count(db, "monitoring") == {second.file_hash: 5}
    assert _count(db, "_superseded_monitoring") == {first.file_hash: 5}


def test_rewritten_state_file_archives_what_it_dropped(db, tmp_path):
    path = tmp_path / "Location" / "Lctns.fit"
    first = import_file(db, _write_locations(path, ["2 May 9:00", "3 May 10:00"]))
    second = import_file(db, _write_locations(path, ["2 May 9:00"]))

    assert _logged(db, path) == [(second.file_hash, "success")]
    live = db.conn.execute("SELECT import_id, name FROM location")
    assert [tuple(row) for row in live] == [(second.import_id, "2 May 9:00")]
    archived = db.conn.execute("SELECT import_id, name FROM _superseded_location ORDER BY name")
    assert [tuple(row) for row in archived] == [
        (first.import_id, "2 May 9:00"),
        (first.import_id, "3 May 10:00"),
    ]
    assert _count(db, "_superseded_import_log") == {first.file_hash: 1}


def test_force_resolves_a_stale_import_at_the_same_path(db, tmp_path):
    path = _write_monitor(tmp_path / "Monitor" / "M1.FIT", T0, 5)
    current = import_file(db, path)
    earlier = int((T0 - timedelta(hours=1)).timestamp())
    stale = db.log_import("stale", str(path), "Monitor_M1", "Monitor", 10, 2)
    db.insert_rows(
        "monitoring",
        [
            {"import_id": stale, "timestamp": None, "timestamp_16": 1234, "heart_rate": 70},
            {"import_id": stale, "timestamp": earlier, "timestamp_16": None, "heart_rate": 71},
        ],
    )
    db.conn.commit()

    result = import_directory(db, path.parent, force=True)

    assert result.files_imported == 1
    assert _logged(db, path) == [(current.file_hash, "success")]
    assert _count(db, "monitoring") == {current.file_hash: 6}
    assert _count(db, "_superseded_monitoring") == {"stale": 1}
    assert db.monitoring_files_missing_timestamp() == set()


def _live_rows(db):
    return {
        table: db.conn.execute(
            f'SELECT id, import_id, {stamp} FROM "{table}" ORDER BY id'
        ).fetchall()
        for table, stamp in (
            ("file_id", "time_created"),
            ("monitoring_info", "timestamp"),
            ("monitoring", "timestamp"),
        )
    }


def test_a_restored_version_is_live_again_and_displaces_the_newer_one(db, tmp_path):
    path = tmp_path / "Monitor" / "M1.FIT"
    first = import_file(db, _write_monitor(path, T0, 5))
    before = _live_rows(db)
    second = import_file(db, _write_monitor(path, T0, 10))

    restored, displaced, archived = db.restore_import(first.import_id)

    assert displaced == [second.import_id]
    assert (restored, archived) == (1 + 1 + 5, 1 + 1 + 10)
    assert _live_rows(db) == before
    assert _logged(db, path) == [(first.file_hash, "success")]
    assert _archived_log(db) == [(second.file_hash, "success")]
    assert import_directory(db, path.parent).files_skipped == 1
    assert _logged(db, path) == [(first.file_hash, "success")]

    db.restore_import(second.import_id)
    assert _logged(db, path) == [(second.file_hash, "success")]
    assert _count(db, "monitoring") == {second.file_hash: 10}
    assert _count(db, "_superseded_monitoring") == {first.file_hash: 5}


def test_restoring_a_version_whose_history_was_folded_keeps_every_row_once(db, tmp_path):
    path = tmp_path / "Monitor" / "M1.FIT"
    first = import_file(db, _write_monitor(path, T0, 5))
    second = import_file(db, _write_monitor(path, T0 + timedelta(days=1), 5))

    db.restore_import(first.import_id)

    assert _logged(db, path) == [(first.file_hash, "success")]
    live = _monitoring_timestamps(db)
    assert len(live) == len(set(live)) == 10
    assert _count(db, "monitoring") == {first.file_hash: 10}
    assert _count(db, "_superseded_file_id") == {second.file_hash: 1}


def test_a_restored_outdated_copy_becomes_the_live_version(db, tmp_path):
    path = tmp_path / "Monitor" / "M1.FIT"
    newer = import_file(db, _write_monitor(path, T0, 10))
    older = import_file(db, _write_monitor(path, T0, 5))
    assert older.status == "outdated"

    db.restore_import(older.import_id)

    assert _logged(db, path) == [(older.file_hash, "success")]
    assert _count(db, "monitoring") == {older.file_hash: 5}
    assert _count(db, "_superseded_monitoring") == {newer.file_hash: 10}


def test_archived_imports_lists_each_version_with_its_live_replacement(db, tmp_path):
    path = tmp_path / "Monitor" / "M1.FIT"
    first = import_file(db, _write_monitor(path, T0, 5))
    second = import_file(db, _write_monitor(path, T0, 10))

    [listed] = db.archived_imports()

    assert listed["id"] == first.import_id
    assert listed["path"] == "Monitor/M1.FIT"
    assert listed["status"] == "success"
    assert listed["rows"] == 5 + 1 + 1
    assert listed["latest"] == int((T0 + timedelta(minutes=5)).timestamp())
    assert listed["live"] == [second.import_id]


def test_restore_refuses_what_it_cannot_bring_back(db, tmp_path):
    path = tmp_path / "Monitor" / "M1.FIT"
    first = import_file(db, _write_monitor(path, T0, 5))
    import_file(db, _write_monitor(path, T0, 10))

    with pytest.raises(RestoreError, match="not archived"):
        db.restore_import(9999)

    db.log_import(first.file_hash, str(tmp_path / "copy.FIT"), "copy", "Monitor", 1, 0)
    db.conn.commit()
    with pytest.raises(RestoreError, match="same file as live import"):
        db.restore_import(first.import_id)


def test_a_purged_and_excluded_file_is_not_imported_again(db, tmp_path):
    path = _write_monitor(tmp_path / "Monitor" / "M1.FIT", T0, 5)
    first = import_file(db, path)
    db.purge_file(first.file_hash)
    assert db.exclude("hash", first.file_hash)
    assert not db.exclude("hash", first.file_hash)

    result = import_directory(db, path.parent, force=True)

    assert result.files_excluded == 1
    assert result.files_imported == result.files_failed == 0
    assert _count(db, "monitoring") == {}
    assert _logged(db, path) == [(first.file_hash, "purged")]


def test_a_path_exclusion_skips_files_before_hashing(db, tmp_path, monkeypatch):
    _write_monitor(tmp_path / "Monitor" / "M1.FIT", T0, 5)
    _write_monitor(tmp_path / "Sleep" / "S1.FIT", T0, 5)
    db.exclude("path", "Sleep/*")
    hashed = []
    monkeypatch.setattr(importer, "file_hash", lambda p: hashed.append(p.name) or p.name)

    result = import_directory(db, tmp_path)

    assert hashed == ["M1.FIT"]
    assert result.files_excluded == 1
    assert [r.status for r in result.results if r.file_path.endswith("S1.FIT")] == ["excluded"]


def test_a_file_passed_on_its_own_is_excluded_too(db, tmp_path):
    path = _write_monitor(tmp_path / "Monitor" / "M1.FIT", T0, 5)
    db.exclude("path", "Monitor/M1.*")
    assert import_file(db, path).status == "excluded"


def test_removing_an_exclusion_lets_the_file_back_in(db, tmp_path):
    path = _write_monitor(tmp_path / "Monitor" / "M1.FIT", T0, 5)
    db.exclude("hash", importer.file_hash(path))
    assert import_file(db, path).status == "excluded"

    assert db.include("hash", importer.file_hash(path))
    assert not db.include("hash", importer.file_hash(path))
    assert import_file(db, path).status == "success"
    assert db.exclusions() == []


def test_imports_matching_a_glob_include_rows_logged_before_source_paths(db, tmp_path):
    new = import_file(db, _write_monitor(tmp_path / "a" / "Monitor" / "M1.FIT", T0, 5))
    old = import_file(db, _write_monitor(tmp_path / "b" / "Monitor" / "M2.FIT", T0, 6))
    db.conn.execute("UPDATE _import_log SET source_path = NULL WHERE id = ?", (old.import_id,))
    import_file(db, _write_monitor(tmp_path / "c" / "Sleep" / "S1.FIT", T0, 5))

    assert db.imports_matching("Monitor/*") == [new.file_hash, old.file_hash]


def test_force_keeps_rows_folded_from_an_earlier_version(db, tmp_path):
    path = tmp_path / "Monitor" / "M1.FIT"
    first = import_file(db, _write_monitor(path, T0, 5))
    second = import_file(db, _write_monitor(path, T0 + timedelta(days=1), 5))

    assert import_file(db, path, force=True).status == "success"

    assert _count(db, "monitoring") == {second.file_hash: 10}
    assert _count(db, "monitoring_info") == {second.file_hash: 2}
    assert _archive_tables(db) == {"_superseded_file_id", "_superseded_import_log"}
    assert _count(db, "_superseded_file_id") == {first.file_hash: 1}


def test_force_replaces_rows_and_keeps_weather(db, sample_fit):
    first = import_file(db, sample_fit)
    records = _count(db, "record")
    db.insert_rows("weather_hourly", [{"import_id": first.import_id, "hour_timestamp": 3600}])
    db.conn.commit()

    assert import_file(db, sample_fit, force=True).status == "success"

    assert _count(db, "record") == records
    assert _count(db, "weather_hourly") == {first.file_hash: 1}
    assert _archive_tables(db) == set()


def test_failed_reimport_keeps_the_previous_version(db, tmp_path, monkeypatch):
    path = tmp_path / "Monitor" / "M1.FIT"
    first = import_file(db, _write_monitor(path, T0, 5))
    _write_monitor(path, T0, 10)

    def fail():
        raise RuntimeError("disk full")

    monkeypatch.setattr(db, "refresh_tz_offsets", fail)
    second = import_file(db, path)
    monkeypatch.undo()

    assert second.status == "error"
    assert _logged(db, path) == [(first.file_hash, "success"), (second.file_hash, "error")]
    assert _count(db, "monitoring") == {first.file_hash: 5}
    assert _archive_tables(db) == set()

    assert import_file(db, path).status == "success"
    assert _logged(db, path) == [(second.file_hash, "success")]
    assert _count(db, "monitoring") == {second.file_hash: 10}


def _fail_decoding(db, monkeypatch):
    def fail(fit_path):
        raise RuntimeError("disk full")

    monkeypatch.setattr(importer, "_decode", fail)


def _fail_inserting(db, monkeypatch):
    def fail():
        raise RuntimeError("disk full")

    monkeypatch.setattr(db, "refresh_tz_offsets", fail)


def _log_row(db, fhash):
    return db.conn.execute(
        "SELECT id, file_id, status, last_error, last_error_at FROM _import_log"
        " WHERE file_hash = ?",
        (fhash,),
    ).fetchone()


@pytest.mark.parametrize("break_import", [_fail_decoding, _fail_inserting])
def test_failed_force_reimport_keeps_the_success_log_row(db, tmp_path, monkeypatch, break_import):
    path = _write_monitor(tmp_path / "Monitor" / "M1.FIT", T0, 5)
    first = import_file(db, path)
    before = _log_row(db, first.file_hash)

    break_import(db, monkeypatch)
    failed = import_file(db, path, force=True)
    monkeypatch.undo()

    assert failed.status == "error"
    assert _logged(db, path) == [(first.file_hash, "success")]
    after = _log_row(db, first.file_hash)
    assert (after["id"], after["file_id"]) == (before["id"], before["file_id"])
    assert after["last_error"].endswith("disk full")
    assert after["last_error_at"] is not None
    assert _count(db, "monitoring") == {first.file_hash: 5}

    assert import_file(db, path, force=True).status == "success"
    retried = _log_row(db, first.file_hash)
    assert (retried["last_error"], retried["last_error_at"]) == (None, None)


def test_unparseable_new_version_keeps_the_previous_one(db, tmp_path):
    path = tmp_path / "Monitor" / "M1.FIT"
    first = import_file(db, _write_monitor(path, T0, 5))
    path.write_bytes(b"not a FIT file")

    second = import_file(db, path)

    assert second.status == "error"
    assert _logged(db, path) == [(first.file_hash, "success"), (second.file_hash, "error")]
    assert _count(db, "monitoring") == {first.file_hash: 5}


def _rows(db, table, fhash):
    return db.conn.execute(
        f'SELECT COUNT(*) FROM "{table}" WHERE import_id = ?', (_key(db, fhash),)
    ).fetchone()[0]


def test_a_file_imported_meanwhile_by_another_process_is_skipped(db, tmp_path, monkeypatch):
    path = _write_monitor(tmp_path / "Monitor" / "a.fit", T0, 5)
    real_decode = importer._decode
    raced = []

    def decode_while_another_process_imports(fit_path):
        decoded = real_decode(fit_path)
        if not raced:
            raced.append(fit_path)
            with Database(db.path) as other:
                assert import_file(other, fit_path).status == "success"
        return decoded

    monkeypatch.setattr(importer, "_decode", decode_while_another_process_imports)
    result = import_file(db, path)

    assert result.status == "skipped"
    assert _count(db, "monitoring") == {result.file_hash: 5}
    assert _logged(db, path) == [(result.file_hash, "success")]


def test_a_crashing_file_does_not_stop_the_files_after_it(db, tmp_path, monkeypatch):
    monitor = tmp_path / "Monitor"
    for samples, name in enumerate(("a.fit", "b.fit", "c.fit"), start=5):
        _write_monitor(monitor / name, T0, samples)
    real_fit_file = fitparse.FitFile

    def fit_file(path, *args, **kwargs):
        if Path(path).name == "b.fit":
            raise TypeError("'>=' not supported between instances of 'tuple' and 'int'")
        return real_fit_file(path, *args, **kwargs)

    monkeypatch.setattr(fitparse, "FitFile", fit_file)
    batch = import_directory(db, tmp_path)

    by_name = {Path(r.file_path).name: r for r in batch.results}
    assert by_name["a.fit"].status == "success"
    assert by_name["c.fit"].status == "success"
    assert by_name["b.fit"].status == "error"
    assert by_name["b.fit"].error_message.startswith("TypeError: ")
    assert batch.files_failed == 1
    assert _logged(db, monitor / "b.fit") == [(by_name["b.fit"].file_hash, "error")]


def test_a_crash_in_plane_spotting_detection_is_logged(db, tmp_path, monkeypatch):
    path = _write_monitor(tmp_path / "Monitor" / "M1.FIT", T0, 5)

    def crash(fit_path):
        raise AttributeError("'NoneType' object has no attribute 'name'")

    monkeypatch.setattr(plane_spotting, "is_plane_spotting_file", crash)
    result = import_file(db, path)

    assert result.status == "error"
    assert result.error_message.startswith("AttributeError: ")
    assert _logged(db, path) == [(result.file_hash, "error")]


def test_a_crash_while_building_rows_stores_nothing(db, tmp_path, monkeypatch):
    path = _write_monitor(tmp_path / "Monitor" / "M1.FIT", T0, 5)

    def crash(self, message, timestamp):
        raise ValueError("bad field")

    monkeypatch.setattr(monitoring.Timestamp16, "resolve", crash)
    result = import_file(db, path)

    assert result.status == "error"
    assert result.error_message == "ValueError: bad field"
    assert _rows(db, "monitoring", result.file_hash) == 0
    assert _logged(db, path) == [(result.file_hash, "error")]


def test_an_unreadable_file_is_reported_and_the_run_continues(db, tmp_path, monkeypatch):
    monitor = tmp_path / "Monitor"
    unreadable = _write_monitor(monitor / "a.fit", T0, 5)
    readable = _write_monitor(monitor / "b.fit", T0, 6)
    real_file_hash = importer.file_hash

    def file_hash(path):
        if Path(path) == unreadable:
            raise PermissionError(13, "Permission denied", str(path))
        return real_file_hash(path)

    monkeypatch.setattr(importer, "file_hash", file_hash)
    batch = import_directory(db, tmp_path)

    by_name = {Path(r.file_path).name: r for r in batch.results}
    assert by_name["a.fit"].status == "error"
    assert by_name["a.fit"].error_message.startswith("PermissionError: ")
    assert by_name["b.fit"].status == "success"
    assert _logged(db, unreadable) == []
    assert _logged(db, readable) == [(by_name["b.fit"].file_hash, "success")]


def _corrupt(data, rng):
    body = bytearray(data[:-2])
    header_size = body[0]
    for _ in range(rng.randint(1, 4)):
        body[rng.randrange(header_size, len(body))] = rng.randrange(256)
    return bytes(body) + Crc.calculate(bytes(body)).to_bytes(2, "little")


@pytest.mark.filterwarnings("ignore")
def test_corrupted_files_never_raise_out_of_import(db, sample_fit):
    rng = random.Random(20261109)
    original = sample_fit.read_bytes()
    for variant in range(40):
        path = sample_fit.with_name(f"corrupt-{variant:02d}.fit")
        path.write_bytes(_corrupt(original, rng))
        assert import_file(db, path).status in {"success", "error"}


def _write_with_undocumented(path, start, samples, every=timedelta(minutes=1)):
    writer = FitWriter()
    writer.add("file_id", type="activity", manufacturer="garmin", time_created=start)
    for sample in range(samples):
        when = start + sample * every
        writer.add("record", timestamp=when, heart_rate=100 + sample)
        writer.add("unknown_325", _raw={253: ("uint32", when), 1: ("float32", sample / 2 - 1)})
        writer.add("unknown_233", _raw={2: ("byte", [128, 0, 1, sample])})
    return _write(path, writer)


def _raw_messages(db, fhash, table="_raw_message"):
    rows = db.conn.execute(
        f'SELECT mesg_num, seq, timestamp, fields FROM "{table}" WHERE import_id = ? ORDER BY seq',
        (_key(db, fhash),),
    )
    return [(row[0], row[1], row[2], json.loads(row[3])) for row in rows]


def _unknown_count(db, fhash):
    return db.conn.execute(
        "SELECT unknown_message_count FROM _import_log WHERE file_hash = ?", (fhash,)
    ).fetchone()[0]


def test_undocumented_messages_are_kept_raw(db, tmp_path):
    path = _write_with_undocumented(tmp_path / "Activity" / "a.fit", T0, 2)

    result = import_file(db, path)

    second = int((T0 + timedelta(minutes=1)).timestamp())
    fit_time = int(T0.timestamp()) - FIT_EPOCH
    assert result.unknown_message_count == 4
    assert "_raw_message" not in result.tables_affected
    assert _raw_messages(db, result.file_hash) == [
        (325, 2, int(T0.timestamp()), {"253": ["uint32", fit_time], "1": ["float32", -1.0]}),
        (233, 3, None, {"2": ["byte", [128, 0, 1, 0]]}),
        (325, 5, second, {"253": ["uint32", fit_time + 60], "1": ["float32", -0.5]}),
        (233, 6, None, {"2": ["byte", [128, 0, 1, 1]]}),
    ]
    assert _unknown_count(db, result.file_hash) == 4
    assert db.stale_imports() == {}
    assert db.raw_message_stats() == [(233, 2, 1), (325, 2, 1)]


def test_a_relative_timestamp_on_an_undocumented_message_is_not_a_date(db, tmp_path):
    writer = FitWriter()
    writer.add("file_id", type="activity", manufacturer="garmin", time_created=T0)
    writer.add("unknown_325", _raw={253: ("uint32", 1234), 1: ("float32", 1.5)})
    result = import_file(db, _write(tmp_path / "Activity" / "a.fit", writer))

    assert _raw_messages(db, result.file_hash) == [
        (325, 1, None, {"253": ["uint32", 1234], "1": ["float32", 1.5]})
    ]


def test_sample_activity_keeps_its_undocumented_messages(db, sample_fit):
    result = import_file(db, sample_fit)

    stored = [mesg_num for mesg_num, *_ in _raw_messages(db, result.file_hash)]
    assert len(stored) == result.unknown_message_count == 5
    assert set(stored) == {22, 79, 140, 141, 147}


def test_force_does_not_double_undocumented_messages(db, tmp_path):
    path = _write_with_undocumented(tmp_path / "Activity" / "a.fit", T0, 3)
    first = import_file(db, path)
    before = _raw_messages(db, first.file_hash)

    assert import_file(db, path, force=True).status == "success"

    assert _raw_messages(db, first.file_hash) == before
    assert _archive_tables(db) == set()


def test_a_new_version_archives_the_undocumented_messages_it_covers(db, tmp_path):
    path = tmp_path / "Activity" / "a.fit"
    first = import_file(db, _write_with_undocumented(path, T0, 3))
    second = import_file(db, _write_with_undocumented(path, T0 + timedelta(minutes=1), 3))

    t0 = int(T0.timestamp())
    live = [(m, ts) for m, _seq, ts, _f in _raw_messages(db, second.file_hash)]
    assert sorted(live, key=str) == sorted(
        [(325, t0), (325, t0 + 60), (325, t0 + 120), (325, t0 + 180), *[(233, None)] * 3],
        key=str,
    )
    archived = _raw_messages(db, first.file_hash, "_superseded_raw_message")
    assert [(m, ts) for m, _seq, ts, _f in archived] == [
        (233, None),
        (325, t0 + 60),
        (233, None),
        (325, t0 + 120),
        (233, None),
    ]
    assert _count(db, "_raw_message") == {second.file_hash: 7}


def _write_with_dev_field(path, name, records, native_field_num=None, scale=None):
    writer = FitWriter()
    writer.add("file_id", type="activity", manufacturer="garmin", time_created=T0)
    writer.add("developer_data_id", developer_data_index=0)
    writer.add(
        "field_description",
        developer_data_index=0,
        field_definition_number=0,
        fit_base_type_id=0x84,
        field_name=name,
        native_field_num=native_field_num,
        scale=scale,
    )
    for second, native, dev in records:
        writer.add(
            "record",
            _dev=[(0, "uint16", 2, dev)],
            timestamp=T0 + timedelta(seconds=second),
            **native,
        )
    return _write(path, writer)


def _dev_extras(db, fhash):
    rows = db.conn.execute(
        "SELECT _extra FROM record WHERE import_id = ? AND _extra IS NOT NULL ORDER BY id",
        (_key(db, fhash),),
    )
    return [
        (key.removeprefix("dev:"), value)
        for (extra,) in rows
        for key, value in json.loads(extra).items()
        if key.startswith("dev:")
    ]


def test_a_developer_field_does_not_overwrite_the_native_field(db, tmp_path):
    path = _write_with_dev_field(
        tmp_path / "Activity" / "a.fit", "power", [(0, {"power": 200}, 999)], native_field_num=7
    )
    result = import_file(db, path)

    assert db.conn.execute("SELECT power FROM record").fetchone()[0] == 200
    assert _dev_extras(db, result.file_hash) == [("power", [999, None])]


def test_a_developer_field_declaring_a_native_field_fills_it_when_absent(db, tmp_path):
    path = _write_with_dev_field(
        tmp_path / "Activity" / "a.fit",
        "power",
        [(0, {"power": 200}, 999), (1, {}, 321)],
        native_field_num=7,
    )
    result = import_file(db, path)

    powers = db.conn.execute("SELECT power FROM record ORDER BY timestamp").fetchall()
    assert [row[0] for row in powers] == [200, 321]
    assert _dev_extras(db, result.file_hash) == [("power", [999, None]), ("power", [321, None])]


def test_a_scaled_developer_field_fills_its_native_field_in_physical_units(db, tmp_path):
    path = _write_with_dev_field(
        tmp_path / "Activity" / "a.fit", "power", [(0, {}, 2105)], native_field_num=7, scale=10
    )
    result = import_file(db, path)

    assert db.conn.execute("SELECT power FROM record").fetchone()[0] == 210.5
    assert _dev_extras(db, result.file_hash) == [("power", [210.5, None])]


def test_a_developer_field_named_like_a_native_one_stays_extra(db, tmp_path):
    path = _write_with_dev_field(tmp_path / "Activity" / "a.fit", "distance", [(0, {}, 1234)])
    result = import_file(db, path)

    assert db.conn.execute("SELECT distance FROM record").fetchone()[0] is None
    assert _dev_extras(db, result.file_hash) == [("distance", [1234, None])]


def test_a_fit_field_named_id_does_not_become_the_row_id(db, tmp_path):
    keys = []
    for name in ("a.fit", "b.fit"):
        writer = FitWriter()
        writer.add("file_id", type="settings", manufacturer="garmin", time_created=T0)
        writer.add("bike_profile", name=name, id=7)
        result = import_file(db, _write(tmp_path / "Settings" / name, writer))
        keys.append(result.import_id)

    assert [status for _, status in _logged(db, tmp_path / "Settings" / "b.fit")] == ["success"]
    rows = db.conn.execute("SELECT id, import_id, _extra FROM bike_profile ORDER BY id").fetchall()
    assert len(rows) == 2 and 7 not in [row["id"] for row in rows]
    assert [(row["import_id"], row["_extra"]) for row in rows] == [
        (keys[0], '{"id":7}'),
        (keys[1], '{"id":7}'),
    ]


def test_a_timestamp_field_outside_def_253_fills_the_timestamp_column(db, tmp_path):
    writer = FitWriter()
    writer.add("file_id", type="course", manufacturer="garmin", time_created=T0)
    writer.add("course_point", timestamp=T0, name="Turn")
    import_file(db, _write(tmp_path / "Courses" / "c.fit", writer))

    stored = db.conn.execute("SELECT timestamp FROM course_point").fetchone()[0]
    assert stored == int(T0.timestamp())
    assert db.conn.execute("SELECT _extra FROM course_point").fetchone()[0] is None


def _write_pre_sync_activity(path):
    writer = FitWriter()
    writer.add("file_id", type="activity", manufacturer="garmin", time_created=T0)
    writer.add("record", timestamp=1234, heart_rate=90)
    writer.add("record", timestamp=T0, heart_rate=120)
    writer.add("session", timestamp=1300, start_time=1200, sport="running")
    writer.add("activity", timestamp=1300, local_timestamp=1400)
    return _write(path, writer)


def _snapshot(db, table):
    rows = db.conn.execute(f'SELECT * FROM "{table}" ORDER BY id').fetchall()
    return [
        {k: json.loads(v) if k == "_extra" and v else v for k, v in dict(r).items() if k != "id"}
        for r in rows
    ]


def _write_promotable(path, add):
    writer = FitWriter()
    writer.add("file_id", type="activity", manufacturer="garmin", time_created=T0)
    add(writer)
    return _write(path, writer)


@pytest.mark.parametrize(
    "mesg_num, def_num, table, add, column, value",
    [
        pytest.param(
            20,
            3,
            "record",
            lambda w: w.add("record", timestamp=T0, heart_rate=150),
            "heart_rate",
            150,
            id="plain",
        ),
        pytest.param(
            20,
            9,
            "record",
            lambda w: w.add("record", timestamp=T0, grade=2.5),
            "grade",
            2.5,
            id="scaled",
        ),
        pytest.param(
            78, 0, "hrv", lambda w: w.add("hrv", time=[0.5, 0.75]), "time", "[0.5,0.75]", id="array"
        ),
        pytest.param(
            21,
            1,
            "event",
            lambda w: w.add("event", timestamp=T0, event="timer", event_type="start"),
            "event_type",
            "start",
            id="enum",
        ),
        pytest.param(
            29, 0, "location", lambda w: w.add("location", name="Home"), "name", "Home", id="string"
        ),
        pytest.param(
            0,
            2,
            "file_id",
            lambda w: w.add("device_info", timestamp=T0, manufacturer="garmin"),
            "garmin_product",
            "fenix7",
            id="subfield",
        ),
        pytest.param(
            18,
            2,
            "session",
            lambda w: w.add("session", timestamp=T0, start_time=T0, sport="running"),
            "start_time",
            int(T0.timestamp()),
            id="date-time",
        ),
        pytest.param(
            18,
            2,
            "session",
            lambda w: w.add("session", timestamp=T0, start_time=1200, sport="running"),
            "start_time",
            None,
            id="pre-sync-time",
        ),
    ],
)
def test_a_newly_documented_field_is_promoted_as_a_fresh_import_stores_it(
    tmp_path, monkeypatch, mesg_num, def_num, table, add, column, value
):
    writer = FitWriter()
    writer.add(
        "file_id", type="activity", manufacturer="garmin", garmin_product="fenix7", time_created=T0
    )
    add(writer)
    path = _write(tmp_path / "Activity" / "a.fit", writer)

    with Database(tmp_path / "evolving.db") as db:
        _hide_field(monkeypatch, mesg_num, def_num)
        db.init_schema()
        import_file(db, path)
        assert db.stale_imports() == {}
        monkeypatch.undo()
        db.init_schema()

        promoted = _snapshot(db, table)
        assert value in [row[column] for row in promoted]
        assert db.stale_imports() == {}
        import_file(db, path, force=True)
        assert _snapshot(db, table) == promoted


def test_a_pre_sync_time_stays_in_extra_under_its_name(tmp_path, monkeypatch):
    path = _write_promotable(
        tmp_path / "Activity" / "a.fit",
        lambda w: w.add("session", timestamp=T0, start_time=1200, sport="running"),
    )
    with Database(tmp_path / "evolving.db") as db:
        _hide_field(monkeypatch, 18, 2)
        db.init_schema()
        import_file(db, path)
        monkeypatch.undo()
        db.init_schema()

        row = db.conn.execute("SELECT start_time, _extra FROM session").fetchone()
        assert (row[0], json.loads(row[1])) == (None, {"start_time": 1200})


def test_archived_rows_and_their_log_are_promoted(tmp_path, monkeypatch):
    path = tmp_path / "Activity" / "a.fit"
    with Database(tmp_path / "evolving.db") as db:
        _hide_field(monkeypatch, 20, 3)
        db.init_schema()
        _write_promotable(path, lambda w: w.add("record", timestamp=T0, heart_rate=150))
        old = import_file(db, path)
        _write_promotable(path, lambda w: w.add("record", timestamp=T0, heart_rate=160))
        import_file(db, path)
        before = db.conn.execute("SELECT _extra FROM _superseded_record").fetchall()
        assert [r[0] for r in before] == ['{"3":150}']
        monkeypatch.undo()
        db.init_schema()

        archived = db.conn.execute("SELECT heart_rate, _extra FROM _superseded_record")
        assert [tuple(r) for r in archived] == [(150, None)]
        live = db.conn.execute("SELECT heart_rate, _extra FROM record").fetchall()
        assert [tuple(r) for r in live] == [(160, None)]
        undecoded = db.conn.execute(
            "SELECT undecoded FROM _superseded_import_log WHERE id = ?", (old.import_id,)
        ).fetchone()[0]
        assert json.loads(undecoded)["fields"] == {}


def test_a_row_whose_reference_cannot_be_resolved_keeps_its_field(tmp_path, monkeypatch):
    paths = []
    for serial, name in enumerate(("a.fit", "b.fit"), start=1):
        writer = FitWriter()
        writer.add(
            "file_id",
            type="activity",
            manufacturer="garmin",
            garmin_product="fenix7",
            serial_number=serial,
        )
        paths.append(_write(tmp_path / "Activity" / name, writer))
    with Database(tmp_path / "evolving.db") as db:
        _hide_field(monkeypatch, 0, 2)
        db.init_schema()
        kept, promoted = (import_file(db, path).import_id for path in paths)
        db.conn.execute(
            "UPDATE file_id SET manufacturer = 'not_a_manufacturer' WHERE import_id = ?", (kept,)
        )
        db.conn.commit()
        monkeypatch.undo()
        db.init_schema()

        rows = db.conn.execute("SELECT import_id, garmin_product, _extra FROM file_id")
        found = {r[0]: (r[1], r[2] and list(json.loads(r[2]))) for r in rows}
        assert found == {kept: (None, ["2"]), promoted: ("fenix7", None)}
        assert db.stale_imports() == {file_hash(paths[0]): {"profile"}}


def test_a_field_new_to_the_profile_is_promoted_in_files_without_provenance(tmp_path, monkeypatch):
    path = _write_promotable(
        tmp_path / "Activity" / "a.fit",
        lambda w: w.add("record", timestamp=T0, heart_rate=150),
    )
    with Database(tmp_path / "evolving.db") as db:
        _hide_field(monkeypatch, 20, 3)
        db.init_schema()
        import_file(db, path)
        db.conn.execute("UPDATE _import_log SET undecoded = NULL")
        db.conn.commit()
        monkeypatch.undo()
        db.init_schema()

        row = db.conn.execute("SELECT heart_rate, _extra FROM record").fetchone()
        assert tuple(row) == (150, None)


def test_promotion_runs_once(tmp_path, monkeypatch):
    path = _write_promotable(
        tmp_path / "Activity" / "a.fit",
        lambda w: w.add("record", timestamp=T0, heart_rate=150),
    )
    with Database(tmp_path / "evolving.db") as db:
        _hide_field(monkeypatch, 20, 3)
        db.init_schema()
        import_file(db, path)
        monkeypatch.undo()
        db.init_schema()

        def scan(*args):
            raise AssertionError("scanned again")

        monkeypatch.setattr(Database, "_promote_fields", scan)
        db.init_schema()


def _log_provenance(db, fhash):
    row = db.conn.execute(
        "SELECT message_count, unknown_message_count, undecoded FROM _import_log"
        " WHERE file_hash = ?",
        (fhash,),
    ).fetchone()
    return row[0], row[1], json.loads(row[2])


@pytest.mark.parametrize(
    "mesg_num, table, add",
    [
        pytest.param(78, "hrv", lambda w: w.add("hrv", time=[0.5, 0.75]), id="array"),
        pytest.param(
            23,
            "device_info",
            lambda w: w.add(
                "device_info",
                timestamp=T0,
                manufacturer="garmin",
                garmin_product="fenix7",
                software_version=12.34,
                _raw={200: ("uint8", 7)},
            ),
            id="subfield-scale-and-undocumented-field",
        ),
        pytest.param(
            23,
            "device_info",
            lambda w: w.add("device_info", timestamp=1200, manufacturer="garmin"),
            id="pre-sync-timestamp",
        ),
    ],
)
def test_a_newly_documented_message_is_decoded_as_a_fresh_import_stores_it(
    tmp_path, monkeypatch, mesg_num, table, add
):
    path = _write_promotable(tmp_path / "Activity" / "a.fit", add)
    with Database(tmp_path / "evolving.db") as db:
        monkeypatch.delitem(MESSAGE_TYPES, mesg_num)
        db.init_schema()
        fhash = import_file(db, path).file_hash
        assert [m for m, *_ in _raw_messages(db, fhash)] == [mesg_num]
        monkeypatch.undo()
        db.init_schema()

        decoded = _snapshot(db, table)
        provenance = _log_provenance(db, fhash)
        assert decoded
        assert _raw_messages(db, fhash) == []
        assert db.stale_imports() == {}
        import_file(db, path, force=True)
        assert _snapshot(db, table) == decoded
        assert _log_provenance(db, fhash) == provenance


def test_decoded_messages_keep_their_file_order(tmp_path, monkeypatch):
    path = _write_promotable(
        tmp_path / "Activity" / "a.fit",
        lambda w: [w.add("hrv", time=[n / 10]) for n in range(1, 4)],
    )
    with Database(tmp_path / "evolving.db") as db:
        _hide_hrv(monkeypatch)
        db.init_schema()
        import_file(db, path)
        monkeypatch.undo()
        db.init_schema()

        rows = db.conn.execute("SELECT time FROM hrv ORDER BY id").fetchall()
        assert [r[0] for r in rows] == [0.1, 0.2, 0.3]


def test_archived_raw_messages_are_decoded_into_the_archive_and_restore(tmp_path, monkeypatch):
    path = tmp_path / "Activity" / "a.fit"
    with Database(tmp_path / "evolving.db") as db:
        _hide_hrv(monkeypatch)
        db.init_schema()
        _write_promotable(path, lambda w: w.add("hrv", time=[0.5]))
        old = import_file(db, path)
        _write_promotable(path, lambda w: w.add("hrv", time=[0.75]))
        new = import_file(db, path)
        assert _raw_messages(db, old.file_hash, "_superseded_raw_message")
        monkeypatch.undo()
        db.init_schema()

        assert db.conn.execute("SELECT COUNT(*) FROM _superseded_raw_message").fetchone()[0] == 0
        archived = db.conn.execute("SELECT import_id, time FROM _superseded_hrv").fetchall()
        assert [tuple(r) for r in archived] == [(old.import_id, 0.5)]
        live = db.conn.execute("SELECT import_id, time FROM hrv").fetchall()
        assert [tuple(r) for r in live] == [(new.import_id, 0.75)]
        undecoded = db.conn.execute(
            "SELECT undecoded FROM _superseded_import_log WHERE id = ?", (old.import_id,)
        ).fetchone()[0]
        assert json.loads(undecoded)["messages"] == []

        db.restore_import(old.import_id)
        live = db.conn.execute("SELECT import_id, time FROM hrv").fetchall()
        assert [tuple(r) for r in live] == [(old.import_id, 0.5)]
        archived = db.conn.execute("SELECT import_id, time FROM _superseded_hrv").fetchall()
        assert [tuple(r) for r in archived] == [(new.import_id, 0.75)]


def test_messages_that_need_their_file_stay_raw(tmp_path, monkeypatch):
    path = _write_promotable(
        tmp_path / "Activity" / "a.fit",
        lambda w: (
            w.add("event", timestamp=T0, event="timer", event_type="start"),
            w.add("hrv", time=[0.5]),
        ),
    )
    with Database(tmp_path / "evolving.db") as db:
        monkeypatch.delitem(MESSAGE_TYPES, 21)
        _hide_hrv(monkeypatch)
        db.init_schema()
        fhash = import_file(db, path).file_hash
        db.conn.execute(
            "UPDATE _raw_message SET fields = json_set(fields, '$.\"dev0.1\"', json('[\"uint8\", 3]'))"
            " WHERE mesg_num = 78"
        )
        db.conn.commit()
        monkeypatch.undo()
        db.init_schema()

        assert sorted(m for m, *_ in _raw_messages(db, fhash)) == [21, 78]
        assert _count(db, "event") == _count(db, "hrv") == {}
        assert _log_provenance(db, fhash)[2]["messages"] == [21, 78]
        assert db.stale_imports() == {fhash: {"profile"}}


def test_a_decoded_time_zone_source_refreshes_the_offsets(tmp_path, monkeypatch):
    with Database(tmp_path / "evolving.db") as db:
        db.init_schema()
        monkeypatch.delitem(MESSAGE_TYPES, 103)
        import_file(db, _write_monitor(tmp_path / "Monitor" / "M1.fit", T0, 2))
        assert db.conn.execute("SELECT COUNT(*) FROM _tz_offset").fetchone()[0] == 0
        monkeypatch.undo()
        db.init_schema()

        offsets = db.conn.execute("SELECT offset_seconds FROM _tz_offset").fetchall()
        assert [r[0] for r in offsets] == [-4 * 3600]


def test_raw_message_decoding_runs_once(tmp_path, monkeypatch):
    path = _write_promotable(tmp_path / "Activity" / "a.fit", lambda w: w.add("hrv", time=[0.5]))
    with Database(tmp_path / "evolving.db") as db:
        _hide_hrv(monkeypatch)
        db.init_schema()
        import_file(db, path)
        monkeypatch.undo()
        db.init_schema()

        def scan(*args):
            raise AssertionError("decoded again")

        monkeypatch.setattr(Database, "_decode_raw_messages", scan)
        db.init_schema()


def test_a_relative_timestamp_is_not_stored_as_a_date(db, tmp_path):
    result = import_file(db, _write_pre_sync_activity(tmp_path / "Activity" / "a.fit"))

    records = db.conn.execute("SELECT timestamp, heart_rate FROM record ORDER BY id")
    assert [tuple(row) for row in records] == [(None, 90), (int(T0.timestamp()), 120)]
    session = db.conn.execute("SELECT timestamp, start_time, sport FROM session").fetchone()
    assert tuple(session) == (None, None, "running")
    activity = db.conn.execute("SELECT timestamp, local_timestamp FROM activity").fetchone()
    assert tuple(activity) == (None, None)
    extras = {
        table: [
            json.loads(row[0]) if row[0] else None
            for row in db.conn.execute(
                f"SELECT _extra FROM {table} WHERE import_id = ? ORDER BY id", (result.import_id,)
            )
        ]
        for table in ("record", "session", "activity")
    }
    assert extras == {
        "record": [{"timestamp": 1234}, None],
        "session": [{"start_time": 1200, "timestamp": 1300}],
        "activity": [{"local_timestamp": 1400, "timestamp": 1300}],
    }
    assert db.files_with_relative_times() == set()


def test_a_relative_compressed_timestamp_on_an_undocumented_message_is_not_a_date(tmp_path):
    writer = FitWriter()
    writer.add("file_id", type="activity", manufacturer="garmin", time_created=T0)
    writer.add("unknown_325", _raw={1: ("float32", 1.5)})
    path = _write(tmp_path / "Activity" / "a.fit", writer)
    message = next(m for m in fitparse.FitFile(str(path)).get_messages() if m.mesg_num == 325)
    message.fields.append(
        FieldData(
            field_def=None,
            field=FIELD_TYPE_TIMESTAMP,
            parent_field=None,
            value=FIELD_TYPE_TIMESTAMP.render(17),
            raw_value=17,
        )
    )

    assert importer._raw_row(message, 1)["timestamp"] is None


def test_timestamp_correlation_keeps_its_system_time(db, tmp_path):
    writer = FitWriter()
    writer.add("file_id", type="device", manufacturer="garmin", time_created=T0)
    writer.add("timestamp_correlation", timestamp=T0, system_timestamp=4321)
    import_file(db, _write(tmp_path / "Device" / "d.fit", writer))

    stored = db.conn.execute("SELECT timestamp, system_timestamp FROM timestamp_correlation")
    assert tuple(stored.fetchone()) == (int(T0.timestamp()), 4321)


def test_files_imported_with_relative_times_are_reported(db):
    old, older, new, system = 1, 2, 3, 4
    db.insert_rows("session", [{"import_id": old, "timestamp": 1234}])
    db.insert_rows("lap", [{"import_id": old, "start_time": 1200}])
    db.insert_rows("activity", [{"import_id": older, "local_timestamp": 631066834}])
    db.insert_rows("session", [{"import_id": new, "timestamp": int(T0.timestamp())}])
    db.insert_rows("timestamp_correlation", [{"import_id": system, "system_timestamp": 4321}])

    assert db.files_with_relative_times() == {old, older}

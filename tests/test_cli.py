import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from importlib.metadata import version
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
SAMPLE_FIT = PROJECT_ROOT / "data" / "GARMIN" / "Activity" / "2024-01-04-13-20-43.fit"
FIXTURE_FIT = Path(__file__).parent / "fixtures" / "sample.fit"


def _run(*args):
    return subprocess.run(
        [sys.executable, "-m", "grafit.cli", *args],
        check=False,
        capture_output=True,
        text=True,
    )


def test_generate_schema(tmp_path):
    out = tmp_path / "schema.sql"
    result = _run("generate-schema", str(out))
    assert result.returncode == 0
    assert out.exists()
    content = out.read_text()
    assert "CREATE TABLE" in content
    assert "record" in content


def test_provisioned_dashboard_credits(tmp_path):
    dest = tmp_path / "provisioning"
    result = _run("install-provisioning", str(dest))
    assert result.returncode == 0, result.stderr

    for path in (dest / "dashboards").glob("*.json"):
        dashboard = json.loads(path.read_text())
        panels = dashboard["panels"]
        if path.stem in {"location-dashboard", "plane-spotting", "records"}:
            panel = panels[-1]
            assert panel["gridPos"]["y"] == max(
                p["gridPos"]["y"] + p["gridPos"]["h"] for p in panels[:-1]
            )
        else:
            panel = panels[0]
            assert panel["gridPos"]["y"] == 0
            assert min(p["gridPos"]["y"] for p in panels[1:]) == 1
        assert panel["gridPos"]["h"] == 1
        assert panel["options"]["useGrafanaScrollbar"] is False
        assert panel["options"]["add100Percentage"] is False
        header = panel["options"]["html"]
        assert dashboard["title"] in header
        assert 'href="https://github.com/nbr23/grafit"' in header
        assert 'href="https://nbr23.com"' in header
        assert f"GraFIT v{version('grafit')}" in header


def test_init(tmp_path):
    db_path = tmp_path / "test.db"
    result = _run("init", str(db_path))
    assert result.returncode == 0
    assert db_path.exists()


def test_import_and_stats(tmp_path):
    if not SAMPLE_FIT.exists():
        return
    db_path = tmp_path / "test.db"
    result = _run("import", str(SAMPLE_FIT), str(db_path))
    assert result.returncode == 0
    assert "Imported:  1" in result.stdout

    result = _run("stats", str(db_path))
    assert result.returncode == 0
    assert "record" in result.stdout


def test_purge(tmp_path):
    if not SAMPLE_FIT.exists():
        return
    db_path = tmp_path / "test.db"
    _run("import", str(SAMPLE_FIT), str(db_path))
    result = _run("purge", str(db_path), "--file-hash", "nonexistent")
    assert result.returncode == 0


def test_import_exits_3_when_a_file_fails(tmp_path):
    source = tmp_path / "GARMIN"
    source.mkdir()
    (source / "bad.fit").write_bytes(b"not a fit file")
    result = _run("import", str(source), str(tmp_path / "test.db"))
    assert result.returncode == 3
    assert "Failed:    1" in result.stdout
    assert "ERROR:" in result.stdout


def test_import_exits_0_when_every_file_imports(tmp_path):
    source = tmp_path / "GARMIN"
    source.mkdir()
    (source / "sample.fit").write_bytes(FIXTURE_FIT.read_bytes())
    (source / "._sample.fit").write_bytes(b"\x00\x05\x16\x07Mac OS X")
    result = _run("import", str(source), str(tmp_path / "test.db"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Imported:  1" in result.stdout
    assert "Failed:    0" in result.stdout


def test_stats_on_missing_database_creates_nothing(tmp_path):
    db_path = tmp_path / "typo.db"
    result = _run("stats", str(db_path))
    assert result.returncode == 1
    assert "Database not found" in result.stderr
    assert list(tmp_path.iterdir()) == []


def test_purge_on_missing_database_creates_nothing(tmp_path):
    db_path = tmp_path / "typo.db"
    result = _run("purge", str(db_path), "--file-hash", "x")
    assert result.returncode == 1
    assert "Database not found" in result.stderr
    assert list(tmp_path.iterdir()) == []


def test_purge_on_non_grafit_database(tmp_path):
    db_path = tmp_path / "other.db"
    sqlite3.connect(db_path).close()
    result = _run("purge", str(db_path), "--file-hash", "x")
    assert result.returncode == 1
    assert "Not a grafit database" in result.stderr
    assert "Traceback" not in result.stderr


def test_init_refuses_a_database_from_a_newer_grafit(tmp_path):
    db_path = tmp_path / "test.db"
    assert _run("init", str(db_path)).returncode == 0
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE _schema_meta SET value = '3.0.0' WHERE key = 'schema_version'")
    conn.close()

    for command in (["init", str(db_path)], ["purge", str(db_path), "--file-hash", "x"]):
        result = _run(*command)
        assert result.returncode == 1
        assert "written by a newer grafit (schema 3.0.0" in result.stderr
        assert "Traceback" not in result.stderr


def _monitor(path, samples):
    from grafit.demo.fitwrite import FitWriter, timestamp_16

    start = datetime(2026, 3, 17, 4, 0, tzinfo=UTC)
    writer = FitWriter()
    writer.add("file_id", type="monitoring_b", manufacturer="garmin", time_created=start)
    writer.add("monitoring_info", timestamp=start, local_timestamp=start)
    for sample in range(1, samples + 1):
        when = start + timedelta(minutes=sample)
        writer.add("monitoring", timestamp_16=timestamp_16(when), heart_rate=60)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(writer.build())


def test_an_older_copy_is_reported_listed_and_restorable(tmp_path):
    source = tmp_path / "GARMIN"
    db_path = tmp_path / "test.db"
    _monitor(source / "Monitor" / "M1.FIT", 10)
    assert _run("import", str(source), str(db_path)).returncode == 0
    _monitor(source / "Monitor" / "M1.FIT", 5)

    imported = _run("import", str(source), str(db_path))
    assert imported.returncode == 0, imported.stdout + imported.stderr
    assert "Outdated:  1" in imported.stdout
    assert "(import 2)" in imported.stdout

    listed = _run("archived", str(db_path), "--path", "Monitor/*")
    assert listed.returncode == 0
    [row] = [line.split() for line in listed.stdout.splitlines() if line.strip().startswith("2 ")]
    assert row[1] == "outdated" and row[-1] == "Monitor/M1.FIT" and row[-2] == "1"
    assert "No archived versions." in _run("archived", str(db_path), "--path", "Sleep/*").stdout

    restored = _run("restore", str(db_path), "2")
    assert restored.returncode == 0, restored.stderr
    assert "Restored import 2: 7 row(s) live again" in restored.stdout
    assert "Archived import(s) 1 it replaces: 12 row(s)" in restored.stdout

    again = _run("restore", str(db_path), "2")
    assert again.returncode == 1
    assert "Cannot restore: import 2 is not archived" in again.stderr


def test_purge_exclude_keeps_a_file_out_and_exclude_manages_the_list(tmp_path):
    source = tmp_path / "GARMIN"
    db_path = tmp_path / "test.db"
    _monitor(source / "Monitor" / "M1.FIT", 10)
    _run("import", str(source), str(db_path))
    with sqlite3.connect(db_path) as conn:
        [(file_hash,)] = conn.execute("SELECT file_hash FROM _import_log").fetchall()
    conn.close()

    purged = _run("purge", str(db_path), "--file-hash", file_hash, "--exclude")
    assert purged.returncode == 0, purged.stderr
    assert "Excluded it from future imports" in purged.stdout
    assert "Excluded:  1" in _run("import", str(source), str(db_path)).stdout

    added = _run("exclude", str(db_path), "--path", "Monitor/*")
    assert "Excluded path Monitor/*" in added.stdout
    listed = _run("exclude", str(db_path), "--list").stdout
    assert "hash" in listed and file_hash in listed and "Monitor/*" in listed

    _run("exclude", str(db_path), "--remove", "--path", "Monitor/*", "--file-hash", file_hash)
    assert _run("exclude", str(db_path), "--list").stdout == ""
    assert "Imported:  1" in _run("import", str(source), str(db_path)).stdout

    assert _run("exclude", str(db_path)).returncode == 2
    assert _run("exclude", str(db_path), "--list", "--path", "x").returncode == 2


def test_excluding_a_path_reports_files_already_imported(tmp_path):
    source = tmp_path / "GARMIN"
    db_path = tmp_path / "test.db"
    _monitor(source / "Monitor" / "M1.FIT", 10)
    _run("import", str(source), str(db_path))

    added = _run("exclude", str(db_path), "--path", "Monitor/*")

    assert "1 imported file(s) already match" in added.stdout

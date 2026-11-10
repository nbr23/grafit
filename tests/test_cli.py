import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
SAMPLE_FIT = PROJECT_ROOT / "data" / "GARMIN" / "Activity" / "2024-01-04-13-20-43.fit"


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

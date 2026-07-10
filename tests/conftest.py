import pytest
from pathlib import Path

from grafit.db import Database

FIXTURES_DIR = Path(__file__).parent / "fixtures"
SAMPLE_FIT = FIXTURES_DIR / "sample.fit"
PLANE_SPOTTING_FIT = FIXTURES_DIR / "plane_spotting.fit"
PLANE_SPOTTING_RAW_FIT = FIXTURES_DIR / "plane_spotting_raw.fit"


@pytest.fixture
def db(tmp_path):
    db_path = tmp_path / "test.db"
    with Database(db_path) as database:
        database.init_schema()
        yield database


@pytest.fixture
def sample_fit(tmp_path):
    if not SAMPLE_FIT.exists():
        pytest.skip("Sample FIT file not available")
    dated_name = "2024-01-04-13-20-43.fit"
    activity_dir = tmp_path / "Activity"
    activity_dir.mkdir(exist_ok=True)
    dest = activity_dir / dated_name
    dest.write_bytes(SAMPLE_FIT.read_bytes())
    return dest


@pytest.fixture
def plane_spotting_fit(tmp_path):
    activity_dir = tmp_path / "Activity"
    activity_dir.mkdir(exist_ok=True)
    dest = activity_dir / "2026-06-20-21-49-54.fit"
    dest.write_bytes(PLANE_SPOTTING_FIT.read_bytes())
    return dest


@pytest.fixture
def plane_spotting_raw_fit(tmp_path):
    activity_dir = tmp_path / "Activity"
    activity_dir.mkdir(exist_ok=True)
    dest = activity_dir / "2026-06-21-09-00-00.fit"
    dest.write_bytes(PLANE_SPOTTING_RAW_FIT.read_bytes())
    return dest

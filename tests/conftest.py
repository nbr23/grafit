import pytest
from pathlib import Path

from grafit.db import Database

PROJECT_ROOT = Path(__file__).parent.parent
ACTIVITY_DIR = PROJECT_ROOT / "data" / "GARMIN" / "Activity"
SAMPLE_FIT = ACTIVITY_DIR / "2024-01-04-13-20-43.fit"


@pytest.fixture
def db(tmp_path):
    db_path = tmp_path / "test.db"
    with Database(db_path) as database:
        database.init_schema()
        yield database


@pytest.fixture
def sample_fit():
    if not SAMPLE_FIT.exists():
        pytest.skip("Sample FIT file not available")
    return SAMPLE_FIT

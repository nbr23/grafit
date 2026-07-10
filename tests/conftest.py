import importlib.util

import pytest
from pathlib import Path

from grafit.db import Database

FIXTURES_DIR = Path(__file__).parent / "fixtures"
SAMPLE_FIT = FIXTURES_DIR / "sample.fit"


def _load_fixture_generator():
    path = FIXTURES_DIR / "make_plane_spotting_fit.py"
    spec = importlib.util.spec_from_file_location("make_plane_spotting_fit", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The plane-spotting FIT fixtures are built in-memory at test time — binary
# fixtures are grep-proof, so they stay out of the repo.
@pytest.fixture(scope="session")
def _plane_spotting_generator():
    return _load_fixture_generator()


@pytest.fixture(scope="session")
def plane_spotting_bytes(_plane_spotting_generator):
    return _plane_spotting_generator.build(self_describing=True)


@pytest.fixture(scope="session")
def plane_spotting_raw_bytes(_plane_spotting_generator):
    return _plane_spotting_generator.build(self_describing=False)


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
def plane_spotting_fit(tmp_path, plane_spotting_bytes):
    activity_dir = tmp_path / "Activity"
    activity_dir.mkdir(exist_ok=True)
    dest = activity_dir / "2026-06-20-21-49-54.fit"
    dest.write_bytes(plane_spotting_bytes)
    return dest


@pytest.fixture
def plane_spotting_raw_fit(tmp_path, plane_spotting_raw_bytes):
    activity_dir = tmp_path / "Activity"
    activity_dir.mkdir(exist_ok=True)
    dest = activity_dir / "2026-06-21-09-00-00.fit"
    dest.write_bytes(plane_spotting_raw_bytes)
    return dest

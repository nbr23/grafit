import importlib.util
from datetime import date, timedelta
from pathlib import Path

import pytest

from grafit.db import Database
from grafit.demo.generate import generate
from grafit.importer import import_directory

FIXTURES_DIR = Path(__file__).parent / "fixtures"
SAMPLE_FIT = FIXTURES_DIR / "sample.fit"

DEMO_DAYS = 30
DEMO_END = date(2026, 7, 20)
DEMO_SEED = 20260101
LEGACY_DAYS = 20
LEGACY_END = DEMO_END - timedelta(days=DEMO_DAYS - 1) + timedelta(days=6)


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


@pytest.fixture(scope="session")
def demo_tree(tmp_path_factory):
    dest = tmp_path_factory.mktemp("demo-garmin")
    generate(dest, days=DEMO_DAYS, end_date=DEMO_END, seed=DEMO_SEED)
    return dest


@pytest.fixture(scope="session")
def demo_db(tmp_path_factory, demo_tree):
    db_path = tmp_path_factory.mktemp("demo-db") / "demo.db"
    with Database(db_path) as database:
        database.init_schema()
        result = import_directory(database, demo_tree)
        assert result.files_failed == 0, [r.error_message for r in result.results if r.failed]
        assert result.files_imported == result.files_processed
        yield database


@pytest.fixture(scope="session")
def legacy_tree(tmp_path_factory):
    dest = tmp_path_factory.mktemp("legacy-garmin")
    generate(dest, days=LEGACY_DAYS, end_date=LEGACY_END, seed=DEMO_SEED, device="legacy_device")
    return dest


@pytest.fixture(scope="session")
def two_device_db(tmp_path_factory, demo_tree, legacy_tree):
    db_path = tmp_path_factory.mktemp("two-device-db") / "two-device.db"
    with Database(db_path) as database:
        database.init_schema()
        for tree in (legacy_tree, demo_tree):
            result = import_directory(database, tree)
            assert result.files_failed == 0, [r.error_message for r in result.results if r.failed]
        yield database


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

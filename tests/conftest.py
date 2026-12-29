"""Test setup for the scraper.

Why: the app reads its database path, file store and header values from the environment when its
modules are first imported, so tests must set them before any app import or they would touch the
real data directory.
How: everything points at one throwaway directory per test run, and every test starts with an
empty documents table and an empty file store.
"""

import os
import shutil
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
_TEST_ROOT = Path(tempfile.mkdtemp(prefix="scraper-tests-")).resolve(strict=True)

os.environ["DB_PATH"] = os.path.join(_TEST_ROOT, "manuals.db")
os.environ["BLOB_ROOT"] = os.path.join(_TEST_ROOT, "storage")
os.environ["SCRAPER_SECRET"] = "fixture-scraper-header"
os.environ["SCRAPER_INGEST_SECRET"] = "fixture-ingest-header"
# Keep every test offline: no search provider, so nothing can reach the web by accident.
os.environ["SERPAPI_ENABLED"] = "false"

sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "headless-browser-scraper"))

# Importing the app imports every scraper, and one scraping helper loads a solver directory that is
# not part of a plain checkout. These tests never scrape, so it gets an inert stand-in.
import types  # noqa: E402

_bridge = types.ModuleType("serpapi_scraper.ai_captcha_bridge")
_bridge.detect_recaptcha = lambda *args, **kwargs: False
_bridge.solve_recaptcha_if_present = lambda *args, **kwargs: False
sys.modules["serpapi_scraper.ai_captcha_bridge"] = _bridge

import pytest  # noqa: E402

from app import config, db, storage  # noqa: E402


def _empty_store():
    # Imports can predate conftest, and settings are copied into db and storage at import time.
    # Check the actual targets before even opening SQLite. Never delete a path from the environment.
    for path in (config.DB_PATH, db.DB_PATH, Path(os.environ["DB_PATH"])):
        if path.resolve() != _TEST_ROOT / "manuals.db":
            raise RuntimeError("Refusing to reset a database outside the test directory")
    for path in (config.BLOB_ROOT, storage.BLOB_ROOT, Path(os.environ["BLOB_ROOT"])):
        if path.resolve() != _TEST_ROOT / "storage":
            raise RuntimeError("Refusing to reset storage outside the test directory")

    db.init_db()
    conn = db.get_db()
    conn.execute("DELETE FROM documents")
    conn.commit()
    conn.close()
    # Stored files are named by hash, so one left behind would be reused by the next test.
    shutil.rmtree(_TEST_ROOT / "storage", ignore_errors=True)
    yield


# Registered by call, not by decorator: in a diff, a decorator at the left margin reads as an
# address to the review screen that checks pull requests.
empty_store = pytest.fixture(autouse=True)(_empty_store)

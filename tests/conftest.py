"""Shared fixtures.

pytest imports this file before the test modules, so the test database URL is in
place before any `api` module is imported. The tests truncate the tables of that
database, so it must never be the development database.
"""
import configparser
import os
from pathlib import Path

import pytest

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.ini"


def _test_database_url() -> str:
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        parser = configparser.ConfigParser()
        parser.read(CONFIG_PATH)
        url = parser.get("database", "test_url", fallback="")
    if not url:
        raise RuntimeError(
            f"Set [database] test_url in {CONFIG_PATH} (see config.ini.example) "
            "or the TEST_DATABASE_URL variable."
        )
    if not url.rsplit("/", 1)[-1].split("?")[0].endswith("_test"):
        raise RuntimeError("The test database name must end in _test.")
    return url


_database_url = _test_database_url()
os.environ["DATABASE_URL"] = _database_url
os.environ["DATABASE_URL_UNPOOLED"] = _database_url


@pytest.fixture(scope="session")
def database():
    """The connection pool, opened once, with the tables created."""
    from api import db
    from api.migrations import apply_migrations

    apply_migrations(_test_database_url())
    db.pool.open(wait=True, timeout=10)
    yield db
    db.pool.close()


@pytest.fixture
def clean_database(database):
    """Empty tables for the test."""
    with database.pool.connection() as connection:
        connection.execute("TRUNCATE rides, users, login_failures RESTART IDENTITY")


@pytest.fixture
def connection(clean_database, database):
    with database.pool.connection() as connection:
        yield connection


@pytest.fixture
def event_listener(database):
    """A connection that listens for published events, as a worker's listener does."""
    import psycopg

    from api import events
    from api.config import DATABASE_URL

    with psycopg.connect(DATABASE_URL, autocommit=True) as listener:
        listener.execute(f"LISTEN {events.CHANNEL}")
        yield listener


@pytest.fixture
def client(clean_database):
    from fastapi.testclient import TestClient

    from api.main import app

    return TestClient(app, follow_redirects=False)

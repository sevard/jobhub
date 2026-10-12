"""Shared helpers and base classes for the tests."""
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from psycopg import Connection

import api.auth as auth

PASSWORD = "correct-horse"
CSRF_FIELD = re.compile(r'name="csrf_token" value="([^"]+)"')
EXPIRED_TOKEN = auth.create_access_token({"sub": "alice"}, timedelta(minutes=-1))
BAD_TOKENS = pytest.mark.parametrize(
    "token", ["not-a-jwt", EXPIRED_TOKEN], ids=["garbage", "expired"]
)


def present[T](value: T | None) -> T:
    """The value, failing the test if it is None."""
    assert value is not None
    return value


def scalar(connection: Connection, query: str, params: tuple = ()):
    """The first column of the first row of a query that must return a row."""
    return present(connection.execute(query, params).fetchone())[0]  # ty: ignore[invalid-argument-type]


def notifications(listener, count=None, wait=1.0):
    """Event payloads received within `wait` seconds; returns early once `count` have arrived."""
    return [n.payload for n in listener.notifies(timeout=wait, stop_after=count)]


class DatabaseMixin:
    """Gives a test class `self.connection`, on tables emptied before every test."""

    connection: Connection

    @pytest.fixture(autouse=True)
    def _use_connection(self, connection):
        self.connection = connection

    def stored_user(self, username):
        return self.connection.execute(
            "SELECT username, password_hash, disabled FROM users WHERE lower(username) = lower(%s)",
            (username,),
        ).fetchone()

    def disable(self, username):
        self.connection.execute(
            "UPDATE users SET disabled = TRUE WHERE username = %s", (username,))
        self.connection.commit()


class WebMixin(DatabaseMixin):
    """Adds `self.client` and helpers for the HTML forms."""

    client: TestClient

    @pytest.fixture(autouse=True)
    def _use_client(self, _use_connection, client):
        self.client = client

    def csrf_token(self, page="/login"):
        match = CSRF_FIELD.search(self.client.get(page).text)
        assert match is not None
        return match.group(1)

    def post_form(self, url, page=None, **fields):
        token = self.csrf_token(page or url)
        return self.client.post(url, data={"csrf_token": token, **fields})

    def signup(self, username="alice", password=PASSWORD):
        return self.post_form("/signup", username=username, password=password)

    def login(self, username="alice", password=PASSWORD):
        return self.post_form("/login", username=username, password=password)

    def create_and_login(self, username="alice"):
        auth.create_user(self.connection, username, PASSWORD)
        response = self.login(username)
        assert response.status_code == 303
        return response

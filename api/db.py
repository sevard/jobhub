from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends
from psycopg import Connection
from psycopg_pool import ConnectionPool

from api.config import DATABASE_URL

# Opened by the app lifespan (or the scripts and tests that need it), not at import time
pool = ConnectionPool(DATABASE_URL, min_size=1, max_size=10, open=False)


def get_db() -> Iterator[Connection]:
    """Borrow a connection for one request; it is rolled back on errors and returned afterwards."""
    with pool.connection() as connection:
        yield connection


DbDep = Annotated[Connection, Depends(get_db)]


def init_db() -> None:
    with pool.connection() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                username TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                disabled BOOLEAN NOT NULL DEFAULT FALSE,
                role TEXT NOT NULL DEFAULT 'driver' CHECK (role IN ('admin', 'driver')),
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        # Usernames are unique regardless of case
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS users_username_lower_idx ON users (lower(username))"
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS rides (
                id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                pickup_location TEXT NOT NULL,
                dropoff_location TEXT NOT NULL,
                pickup_time TIMESTAMP NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open'
                    CHECK (status IN ('open', 'taken', 'cancelled')),
                taken_by INTEGER REFERENCES users(id),
                taken_at TIMESTAMPTZ,
                created_by INTEGER NOT NULL REFERENCES users(id),
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                -- who took a ride, and when, is recorded exactly while it is taken
                CONSTRAINT rides_taken_fields CHECK (
                    CASE WHEN status = 'taken'
                        THEN taken_by IS NOT NULL AND taken_at IS NOT NULL
                        ELSE taken_by IS NULL AND taken_at IS NULL
                    END
                )
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS login_failures (
                id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                username TEXT NOT NULL,
                ip TEXT NOT NULL,
                failed_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS login_failures_ip_user_idx"
            " ON login_failures (ip, username, failed_at)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS login_failures_failed_at_idx ON login_failures (failed_at)"
        )

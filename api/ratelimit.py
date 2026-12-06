"""Login attempt limits, stored in PostgreSQL so every worker sees the same counts.

Failed logins are counted per client IP and username, and per client IP alone.
Within the window, too many failures block further attempts, and a blocked
attempt is refused before the password is checked, whether or not the username
exists. The limits are per client, so one person cannot lock another out.
"""
from fastapi import Request
from psycopg import Connection, sql

from api.config import (
    LOGIN_FAILURE_WINDOW_SECONDS,
    LOGIN_MAX_FAILURES_PER_IP,
    LOGIN_MAX_FAILURES_PER_USER_AND_IP,
)

_USERNAME_KEY_LENGTH = 64


def client_ip(request: Request) -> str:
    """The client address. Behind a reverse proxy, run uvicorn with the proxy's address trusted
    (`--forwarded-allow-ips`) so this is the real client and not the proxy."""
    return request.client.host if request.client else "unknown"


def _key(username: str) -> str:
    return username.strip().lower()[:_USERNAME_KEY_LENGTH]


_BY_USER_AND_IP = sql.SQL("ip = %s AND username = %s")
_BY_IP = sql.SQL("ip = %s")


def _seconds_until_unblocked(
    connection: Connection, where: sql.SQL, params: tuple, max_failures: int
) -> int:
    # The failure that has to age out of the window before the count drops below the limit
    query = sql.SQL(
        "SELECT EXTRACT(EPOCH FROM (failed_at + make_interval(secs => %s) - now()))"
        " FROM login_failures WHERE {where} AND failed_at > now() - make_interval(secs => %s)"
        " ORDER BY failed_at DESC OFFSET %s LIMIT 1"
    ).format(where=where)
    row = connection.execute(
        query,
        (LOGIN_FAILURE_WINDOW_SECONDS, *params, LOGIN_FAILURE_WINDOW_SECONDS, max_failures - 1),
    ).fetchone()
    return 0 if row is None else max(1, int(row[0]) + 1)


def login_retry_after(connection: Connection, username: str, ip: str) -> int:
    """Seconds until this client may try again, or 0 when it is not blocked."""
    return max(
        _seconds_until_unblocked(
            connection, _BY_USER_AND_IP, (ip, _key(username)), LOGIN_MAX_FAILURES_PER_USER_AND_IP
        ),
        _seconds_until_unblocked(connection, _BY_IP, (ip,), LOGIN_MAX_FAILURES_PER_IP),
    )


def record_login_failure(connection: Connection, username: str, ip: str) -> None:
    # Committed here: the route may raise afterwards, which would roll the request back
    connection.execute(
        "DELETE FROM login_failures WHERE failed_at < now() - make_interval(secs => %s)",
        (LOGIN_FAILURE_WINDOW_SECONDS,),
    )
    connection.execute(
        "INSERT INTO login_failures (username, ip) VALUES (%s, %s)", (_key(username), ip)
    )
    connection.commit()


def clear_login_failures(connection: Connection, username: str, ip: str) -> None:
    """Forget the failures of a client that just logged in successfully."""
    connection.execute(
        "DELETE FROM login_failures WHERE ip = %s AND username = %s", (ip, _key(username))
    )
    connection.commit()

"""Small helpers that keep test code type-correct without repeating asserts."""
from psycopg import Connection


def present[T](value: T | None) -> T:
    """The value, failing the test if it is None."""
    assert value is not None
    return value


def scalar(connection: Connection, query: str, params: tuple = ()):
    """The first column of the first row of a query that must return a row."""
    return present(connection.execute(query, params).fetchone())[0]  # ty: ignore[invalid-argument-type]

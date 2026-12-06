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

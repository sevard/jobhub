"""Apply pending database migrations with the direct PostgreSQL connection."""
import sys
from urllib.parse import urlparse

from api.config import DATABASE_URL_UNPOOLED
from api.migrations import apply_migrations


def main() -> int:
    applied = apply_migrations()
    if not applied:
        print("Database schema is up to date.")
        return 0

    database = urlparse(DATABASE_URL_UNPOOLED).path.lstrip("/")
    print(f"Applied migrations to {database}: {', '.join(applied)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

import psycopg

from api.config import BASE_DIR, DATABASE_URL_UNPOOLED

MIGRATIONS_DIR = BASE_DIR / "db" / "migrations"
MIGRATION_LOCK_ID = 7_412_941


def apply_migrations(database_url: str = DATABASE_URL_UNPOOLED) -> tuple[str, ...]:
    """Apply pending SQL migrations in order and return the migration names applied."""
    paths = sorted(MIGRATIONS_DIR.glob("*.sql"))
    applied_now: list[str] = []
    with psycopg.connect(database_url) as connection:
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK_ID,))
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                name TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        applied = {
            row[0]
            for row in connection.execute("SELECT name FROM schema_migrations").fetchall()
        }
        for path in paths:
            if path.name in applied:
                continue
            connection.execute(path.read_bytes(), prepare=False)
            connection.execute(
                "INSERT INTO schema_migrations (name) VALUES (%s)",
                (path.name,),
            )
            applied_now.append(path.name)
    return tuple(applied_now)

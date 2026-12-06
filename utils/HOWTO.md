# How to migrate the database and create an admin

Application commands use the Neon branch selected in `.neon` and the
corresponding connection URLs in `.env`. They do not use the Docker test
database.

## 1. Select a safe branch

```bash
neon checkout dev
```

For a new feature, create a short-lived branch:

```bash
neon checkout BRANCH_NAME --create --env .env
```

## 2. Apply migrations

```bash
uv run python -m utils.migrate_db
```

The command uses `DATABASE_URL_UNPOOLED`, so it is appropriate for schema work.
It is safe to run again when there are no pending migrations.

## 3. Create or promote an admin

```bash
uv run python -m utils.create_admin alice_admin
uv run python -m utils.create_admin some_driver --promote
uv run python -m utils.create_admin some_driver --promote --yes
```

For a new admin, type the password twice at the hidden prompts. Promotion keeps
the existing password and asks for confirmation unless `--yes` is supplied.

## Apply to production

First verify migrations and application behavior on a non-production branch:

```bash
neon checkout production
uv run python -m utils.migrate_db
```

Then check the application and return to the development branch:

```bash
neon checkout dev
```

## Troubleshooting

- **`PoolTimeout`**: verify that the selected Neon compute is available and that
  `.env` was refreshed for the checked-out branch.
- **`relation ... does not exist`**: run `uv run python -m utils.migrate_db`.
- **`Set [database] url ...`**: link the project and pull its environment with
  Neon, or configure the fallback in `config.ini`.
- **Admin username already exists**: use `--promote` only after confirming the
  account and role are the intended target.

The Docker Compose service is for automated tests only. To inspect test data,
use `docker compose exec db psql -U "$POSTGRES_USER" -d jobhub_test`.

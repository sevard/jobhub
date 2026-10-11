# Commands how to run server and execute tests

## Running server

Start PostgreSQL and then the server from the project root with:

```bash
docker compose up -d --wait
uv run fastapi run --port 8080
```

For development with hot reload, use `uv run fastapi dev --port 8080`.

Then open http://127.0.0.1:8080/. Health check: `/api/health`.

## Running tests

Before the first run, make sure `config.ini` exists in the project root (the
tests import the app, which refuses to start without it):

```bash
cp config.ini.example config.ini   # set the user and password in the [database] URLs
cp .env.example .env               # set POSTGRES_USER and POSTGRES_PASSWORD to the same values
```

Run the whole suite from the project root with:

```bash
uv run pytest
```

Add `-q` for shorter output, or `-v` to see each test name and result. This uses
the project's configured Python environment (`pytest` is a dev dependency, and
its settings are under `[tool.pytest.ini_options]` in `pyproject.toml`) and runs
every test under the `tests` directory. A passing run ends with `N passed`.

Run a single file, class or test by its node id, or select tests by name:

```bash
uv run pytest tests/test_auth.py
uv run pytest tests/test_auth.py::LoginRouteTests
uv run pytest tests/test_auth.py::LoginRouteTests::test_disabled_user_can_still_log_in
uv run pytest -k "rate or origin"
```

The tests need PostgreSQL (`docker compose up -d --wait`) and use the separate `jobhub_test` database, so they never read or change the development data. Set `[database] test_url` in `config.ini` (or `TEST_DATABASE_URL`) to use another server; its database name must end in `_test`.

## Linting and type checking

`ruff` (linter) and `ty` (type checker) are dev dependencies, installed by
`uv sync`. Run both from the project root:

```bash
uv run ruff check          # lint; add --fix to apply the safe fixes
uv run ty check            # type check
```

The ruff rules are set under `[tool.ruff.lint]` in `pyproject.toml`.

## How the tests are organised

`tests/conftest.py` sets the test database URL before any `api` module is
imported, and provides the fixtures: `database` (the connection pool, opened once
per run), `clean_database` (empty tables for each test), `connection` and `client`
(a `TestClient`). Test classes (named `*Tests`) use the `DatabaseMixin` and
`WebMixin` helper classes from `tests/helpers.py`, which give each test
`self.connection` and `self.client` through those fixtures. `present` and
`scalar` in the same file avoid `None` handling in the tests, and `BAD_TOKENS`
is a shared parametrize marker. Cases that differ only by input use
`@pytest.mark.parametrize`.

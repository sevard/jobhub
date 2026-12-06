# JobHub TODO

Last updated: 2026-12-06. Earlier context was from main at 5eb6f06, branch
`step_9_add_read_rides`.

## Suggested next slice

Complete ride statuses, the authenticated `GET /api/rides` endpoint, the driver
feed with take/cancel forms, and the corresponding WebSocket events. Treat every
non-disabled driver as eligible for the first end-to-end implementation, keeping
the eligibility decision in one server-side function so it can be refined
later.

## Decision needed first

- [ ] Define "eligible drivers" (AGENTS.md: "limit visibility to eligible drivers").
  Options: every active driver; a per-driver flag set by the admin; by area or
  vehicle type. Simplest start: every non-disabled driver, with the filter in
  one function. This affects the schema and who receives each `/ws` event.

## 1. Core feature: drivers taking rides

- [*] Ride statuses in `api/db.py`: replace the `available` boolean with a
  `status` column (`open`, `taken`, `cancelled`) plus `taken_by` and `taken_at`.
  The schema is now managed by `db/migrations/`; add future changes as ordered
  SQL migrations and apply them to a Neon development branch first.
- [ ] Read endpoint, login required (401 otherwise). Suggest `GET /api/rides`
  instead of the old `GET /api/get_jobs` name, and update AGENTS.md.
- [ ] Driver page with a live feed, plus take and cancel (HTML forms with CSRF,
  no JSON write routes).
  - Take must be one atomic statement (`UPDATE ... WHERE status = 'open'
    RETURNING ...`) so two drivers cannot take the same ride.
  - A driver can cancel only their own ride; it returns to `open`.
- [ ] Broadcast over `/ws` through `manager` after each committed change
  (create, take, cancel, edit). `/ws` already requires login.
- [ ] Admin edit and cancel on the dashboard, with the same broadcast.

## 2. Hardening and operations

- [*] Multi-process broadcasts: `ConnectionManager` is in memory (one worker
  only). Use PostgreSQL `LISTEN/NOTIFY` rather than adding Redis.
  Done: `api/events.py` (`publish_event`, `listen_for_events`), the per-worker
  listener in the lifespan, and `ride_created` published by `POST /admin/rides`;
  tested, also with `fastapi run --workers 3`. The other events (take, cancel,
  edit) and the client handling of events and `resync` come with the driver page
  and those features.
- [*] CSRF secret: `CSRF_SECRET` is random per start, so forms break after a
  restart or across workers. Move it into `config.ini`.
- [*] Cookie `Secure` flag when served over HTTPS; rate-limit login attempts.
- [*] `/ws` Origin check (reject cross-origin handshakes).
- [ ] Friendly error when the database is unreachable (currently a
  `PoolTimeout` traceback, also in `utils/create_admin.py`).
- [*] Dev tooling: add `ruff` and a type checker as dev dependencies (now run
  through `uvx ruff`).
- [*] Refactor the tests to use `pytest` instead of `unittest`: add `pytest` as a
  dev dependency; replace `DatabaseTestCase` and `WebTestCase` with fixtures in
  `tests/conftest.py` (pool, per-test truncate, `TestClient`); set the test
  database URL in `conftest.py` so the `import tests.testdb` ordering rule goes
  away; turn `subTest` loops into `pytest.mark.parametrize`; configure
  `[tool.pytest.ini_options]` in `pyproject.toml`; then change the test command
  in README.md and AGENTS.md to `uv run pytest`. Keep all tests passing.
- [ ] Dockerize the app for deployment/testing if still needed. The existing
  Compose service is deliberately PostgreSQL test infrastructure only.
- [*] Versioned migrations: ordered SQL files under `db/migrations/`, applied
  explicitly through Neon's direct connection.
- [ ] Optional: carry `auth_time` for bearer tokens, or keep them non-renewing.

## 3. Housekeeping

- [*] `pyproject.toml` description still says "lightweight ride-request board".
- [*] `ui/static/fav/favicon_io.zip` is unused; `site.webmanifest` points at
  `/android-chrome-*.png`, which would 404 (icons live under `/ui/static/fav/`).
- [*] `ui/templates/index.html` (landing) and `home.html` (account page) are
  confusingly named; consider renaming to `landing.html` and `account.html`.
- [*] Local `config.ini` still has the unused `[app] development = true`.
- [*] Agent checkpoint refs under `refs/agents/` in the local repo contain an
  old database password in history; never use `git push --mirror`.

## Done recently

- Cleaned stale files, changelog rewritten; main.py aligned with the fastapi skill
- Routes split into routers (pages, admin, endpoints, ws); cookie-user dependencies
- Moved application development to Neon branches; Docker Compose now provides
  only the isolated `jobhub_test` database.
- `utils/create_admin.py` documented in `utils/README.md`
- Sliding login sessions (12 h renewal point, 7-day cap) and login-only `/ws`

# Changelog

## Unreleased

### Added
- Versioned SQL migrations in `db/migrations/`, applied with
  `uv run python -m utils.migrate_db`. The runner uses Neon's direct connection,
  records applied files in `schema_migrations`, and is not called by FastAPI
  startup.
- Admin dashboard at `/admin` where an admin creates ride requests (pickup location, drop-off location, pickup date and time, notes) and sees the list. Rides are stored in a new `rides` table (`api/rides.py`); there is no JSON route for creating them.
- Account roles, `admin` and `driver`. Sign-up always creates a driver; admins are created or promoted with `uv run python -m utils.create_admin USERNAME`. Roles are read from the database and enforced with `get_current_admin` and `get_current_driver`.
- Accounts: sign up, log in and log out through server-rendered forms, a logged-in `/account` page, and an OAuth2 `POST /token` login. Passwords are hashed with Argon2 and a login sets an HttpOnly, `SameSite=Lax` `auth_token` cookie holding a 24-hour JWT.
- CSRF protection on every form.
- A receive-only `/ws` WebSocket for logged-in users and `GET /api/health`.
- Configuration in a git-ignored `config.ini` (see `config.ini.example`) for the JWT secret key, the CSRF secret and the database URL.
- Tests for accounts, roles and ride creation (`uv run pytest`).

### Changed
- Application development now uses Neon branches. The `dev` branch is the
  normal local target, pooled `DATABASE_URL` serves application traffic, and
  direct `DATABASE_URL_UNPOOLED` serves migrations and `LISTEN/NOTIFY`.
- Docker Compose is now test-only and provisions one disposable `jobhub_test`
  database. The test fixture overrides both application connection variables
  so it cannot select the Neon branch.
- Reworked the app into a FastAPI service split into `api/main.py`, `auth.py`, `config.py`, `db.py`, `forms.py` and `rides.py`, with Jinja2 templates in `ui/templates/`.
- The server runs on port 8080 by default.
- Documented the `create_admin` and `migrate_db` tools in `utils/README.md` and
  `utils/HOWTO.md`.
- Housekeeping: renamed the page templates `index.html` to `landing.html` and `home.html` to `account.html`, fixed the icon paths in `site.webmanifest` (and gave the app a name), removed the unused `favicon_io.zip`, and dropped "lightweight" from the project description.
- The CSRF secret is now a required setting (`[auth] csrf_secret` in `config.ini`, or `CSRF_SECRET`) instead of a random value at every start, so forms that are open during a restart, or served by another worker, no longer fail with a CSRF error. Add `csrf_secret` to your `config.ini`.
- Removed `setenv.sh`, which exported a weak `CSRF_SECRET` that would have overridden the real secret from `config.ini`, and an unused `APP_ENV`.
- Login rate limit: 5 failed attempts for the same username and address, or 20 from one address, within 15 minutes block that address (HTTP 429 with `Retry-After`), for `POST /login` and `POST /token`. Blocked attempts are refused before the password is checked, whether or not the username exists; a successful login clears the client's failures. Counts live in the `login_failures` table.
- New `secure_cookies` setting (`[auth]` in `config.ini`, or `SECURE_COOKIES`): `true` adds the `Secure` flag to the login and CSRF cookies. Set it when serving over HTTPS.
- `/ws` now refuses cross-origin handshakes: the `Origin` header a browser sends must have the same host as the request's `Host` header, or be listed in the new `ws_allowed_origins` setting (`[auth]` in `config.ini`, or `WS_ALLOWED_ORIGINS`). Clients without an `Origin` header (not browsers) are still allowed, and still need the login cookie.
- `ruff` and `ty` are now dev dependencies with the rules in `pyproject.toml` (`uv run ruff check`, `uv run ty check`); the code and tests pass both. Added `tests/helpers.py`, renamed a test helper that shadowed `unittest.TestCase.fail`, and made `list_rides` build rows with `zip(..., strict=True)`.
- The tests now use `pytest` instead of `unittest` (`uv run pytest`): fixtures in `tests/conftest.py` replace the `DatabaseTestCase` and `WebTestCase` base classes and the `tests/testdb.py` import-order rule, plain `assert`s replace the `self.assert*` methods, and repeated cases are `@pytest.mark.parametrize` tests, so the run now reports 242 tests (it was 179).
- Events now reach the clients of every worker: `api/events.py` publishes small JSON events with PostgreSQL `LISTEN/NOTIFY` (delivered at commit) and each worker runs a listener, started in the app lifespan, that feeds `ConnectionManager.broadcast`. The listener has its own connection, reconnects when it drops and sends a `resync` event afterwards. `POST /admin/rides` now publishes `{"type": "ride_created", "id": N}` (only the id) after storing the ride; it reaches every logged-in client on every worker. Checked with `fastapi run --workers 3`: 9 admin and driver clients spread over the 3 workers all received the event of a ride created through the form. Client log lines now include the worker process id.
- Ride statuses: the `rides` table has a `status` column (`open`, `taken`, `cancelled`) with `taken_by` and `taken_at` instead of the `available` boolean; the database refuses a taken ride without who and when, and who and when on a ride that is not taken. The admin dashboard shows the status, and for a taken ride the driver's username. Nothing changes the status yet (taking and cancelling are next). This schema is now represented by the initial SQL migration.
- Moved the `create_admin` command-line tool from `api/` to `utils/` (`uv run python -m utils.create_admin`).
- Sliding login sessions: a page request made when less than 12 hours of the 24-hour login token remain sets a fresh 24-hour cookie, so active users stay logged in. The login time is stored in the token (`auth_time`) and renewals stop 7 days after it, so every login ends at most 7 days after the real login. `/ws` now accepts only logged-in users (code 1008 otherwise) and closes with code 1008 when the token expires.
- Moved storage from SQLite to PostgreSQL with `psycopg` and a connection pool. Each request borrows its own connection through the `DbDep` dependency, so route handlers and auth dependencies are plain `def` (run in the threadpool): Argon2 hashing and database calls no longer block the event loop. Application development now uses Neon; Docker Compose is limited to the test database.
- CSRF form validation is now a route dependency, so it runs before the form model is validated.
- Split the routes out of `api/main.py` into `APIRouter` modules (`pages.py`, `admin.py`, `endpoints.py`, `ws.py`); the admin router applies the admin check to every route. Pages read the cookie user through `OptionalUserDep` and `UserDep` dependencies instead of calling `get_current_user` by hand.

### Removed
- The earlier dispatcher/driver job board: the `dispatcher` role (replaced by `admin`), the `jobs` table, the `/post`, `/feed` and `/account/*` routes, the `/api/get_jobs` endpoint, the old templates and tests, and scrypt password hashing (replaced by Argon2). There is no migration; delete an old `jobhub.db` after upgrading.
- Unused leftovers from that version: `ui/static/feed.js`, `ui/static/post.js` and `REVIEW-app.md` (a review of the deleted `api/app.py`).

### Known issues
- Ride requests cannot yet be edited, cancelled, taken or cancelled by drivers, or read through an API.
- Only `ride_created` is published; edits, cancellations and taking rides will publish events when those features exist. Events go to every logged-in client, not just eligible drivers.
- Future schema changes require a new ordered SQL file in `db/migrations/` and
  must be applied with the migration command on a development branch first.

# JobHub

JobHub is a ride-request board built for **drivers**. An admin
publishes a ride request manually, and every eligible driver sees it in real
time, without refreshing the browser. Drivers can take a ride request and
cancel it if an emergency comes up. The FastAPI backend stores data in
PostgreSQL and is designed to broadcast updates to connected browsers over
WebSockets.

> **Status: early development.** Account handling (sign-up, login, logout) is
> in place. The ride-request features described below are not implemented yet;
> see [Current status](#current-status).

## How it works (target design)

1. An admin publishes a ride request (pickup time, pickup and drop-off
   locations, optional note).
2. All eligible drivers see the request appear instantly in their live feed
   over a WebSocket connection.
3. A driver takes the request.
4. If something comes up, the driver cancels it so another driver can take it.
5. The admin can edit or cancel a published request at any time; drivers see
   the change in real time.

## Current status

Working now:

- Sign up, log in and log out through server-rendered forms.
- A logged-in account page at `/account`.
- Password hashing with Argon2 and login sessions in an HttpOnly cookie.
- CSRF protection on every form.
- Roles stored on every account (`admin` or `driver`). Sign-up always creates a
  driver; admins are created from the command line (see [Roles](#roles)).
- An admin dashboard at `/admin` where an admin creates ride requests (see
  [Ride requests](#ride-requests)).
- A bearer-token login endpoint (`POST /token`) and a health check.
- A `/ws` WebSocket endpoint for logged-in users. A ride created by an admin is
  announced on it as `{"type": "ride_created", "id": N}` to the clients of every
  worker (see [WebSocket](#websocket)).

Not implemented yet:

- Editing and cancelling ride requests, and drivers taking or cancelling them.
- The driver pages and live feed, and any read endpoint for ride requests.
- Limiting visibility to eligible drivers.

## Requirements

- Python 3.14 or newer
- [uv](https://docs.astral.sh/uv/)
- Access to the linked Neon project
- Docker for the isolated PostgreSQL test database
- Node.js and npm only when working with Neon's `neon.ts` tooling; they are not
  required to run the Python application

## Run locally

The application uses Neon for development and production. The repository is
linked to project `small-poetry-13828975`, and ordinary development should use
the checked-out `dev` branch rather than `production`.

```bash
uv sync
cp config.ini.example config.ini   # set secret_key and csrf_secret
neon checkout dev                  # if another branch is currently pinned
uv run python -m utils.migrate_db  # apply pending schema migrations
uv run fastapi run --port 8080
```

Create a separate branch for a larger feature:

```bash
neon checkout BRANCH_NAME --create --env .env
uv run python -m utils.migrate_db
```

New branches expire after seven days under the policy in `neon.ts`. The app
loads branch-specific `DATABASE_URL` and `DATABASE_URL_UNPOOLED` values from
the git-ignored `.env`. Never run ordinary development commands while the
checked-out branch is `production`.

Open <http://127.0.0.1:8080/>. Stop the server with `Ctrl+C`. For development
with automatic reload, use:

```bash
uv run fastapi dev --port 8080
```

The app entrypoint (`api.main:app`) is declared under `[tool.fastapi]` in
`pyproject.toml`.

Neon's npm dependencies are configuration tooling rather than Python runtime
dependencies. After `npm install`, `node_modules/` contains their local installed
copies and remains git-ignored. `package.json` and `package-lock.json` are
committed so the Neon tooling can be reproduced.

## Configuration

| Setting | Where | Purpose |
| --- | --- | --- |
| `secret_key` | `config.ini` `[auth]` | Signs the login tokens |
| `csrf_secret` | `config.ini` `[auth]`, or the `CSRF_SECRET` environment variable | Signs the CSRF tokens of the forms |
| `ws_allowed_origins` | `config.ini` `[auth]`, or the `WS_ALLOWED_ORIGINS` environment variable | Extra browser origins allowed to open `/ws`, comma separated; empty by default (see [WebSocket](#websocket)) |
| `secure_cookies` | `config.ini` `[auth]`, or the `SECURE_COOKIES` environment variable | `true` adds the `Secure` flag to the login and CSRF cookies; set it when serving over HTTPS (default `false`) |
| `url`, `unpooled_url`, `test_url` | `config.ini` `[database]`, or `DATABASE_URL` / `DATABASE_URL_UNPOOLED` / `TEST_DATABASE_URL` | PostgreSQL application, direct and test connection URLs |

The settings are read from `config.ini` in the project root. `config.ini` is
git-ignored, and the app refuses to start if a required value is missing.
`config.ini.example` is the committed template. Generate the two secrets with
`python -c "import secrets; print(secrets.token_hex(32))"`. Keep `csrf_secret`
fixed: if it changed (or, as before, was random at every start), forms that are
open during a restart or served by another worker would fail with a CSRF error.

Application traffic uses pooled `DATABASE_URL`. Schema migrations and the
per-worker `LISTEN/NOTIFY` connection use direct `DATABASE_URL_UNPOOLED`.
Configuration falls back to `[database] unpooled_url` or, for non-Neon use, the
application URL. There is no built-in default, so passwords are never in source
code. The app loads the project-root `.env` before reading other settings, and
values already present in the process environment take precedence.

`.env` receives `DATABASE_URL`, `DATABASE_URL_UNPOOLED` and branch metadata from
`neon env pull`. The git-ignored `.neon` file records the linked organization,
project and branch without containing the database password. `neon.ts` is the
committed infrastructure-as-code file: it contains service declarations and
branch policy, not connection strings. The current policy leaves the default
branch unchanged and gives newly created non-default branches a seven-day
expiration.

Docker is reserved for tests. Its `POSTGRES_USER`, `POSTGRES_PASSWORD` and
`POSTGRES_PORT` values may coexist with Neon variables in `.env`; they do not
replace `DATABASE_URL`. Tests explicitly override both Neon connection variables
with `TEST_DATABASE_URL`, so they cannot connect to the checked-out application
branch.

The 24-hour token lifetime, the renewal point (12 hours) and the 7-day session
limit are set in [api/config.py](api/config.py).

## Application pages

| URL | Description |
| --- | --- |
| `/` | Landing page with log in and sign up links (redirects to `/account` when logged in) |
| `/signup` | Sign-up form |
| `/login` | Log-in form (redirects to `/account` when already logged in) |
| `/account` | Account page (redirects to `/login` when logged out); admins also see a link to the dashboard |
| `/admin` | Admin dashboard: new ride request form and the list of ride requests (admins only) |
| `/docs` | Interactive FastAPI API documentation |

Form submissions: `POST /signup`, `POST /login`, `POST /logout` and `POST /admin/rides`. Each form
carries a hidden `csrf_token` field that must match the `fastapi-csrf-token`
cookie.

## Accounts

- Username: 3-32 letters, digits or `_` (case-insensitive and unique).
- Password: 8-128 characters, stored as an Argon2 hash.
- A successful login sets an HttpOnly, `SameSite=Lax` `auth_token` cookie
  holding a JWT that expires after 24 hours. The login is renewed while you are
  active: a page request made when less than 12 hours remain sets a fresh 24-hour
  cookie, so only users idle for more than 24 hours must log in again. A login
  still ends 7 days after the real login, however active the user is: the login
  time is stored in the token (`auth_time`) and carried over each renewal.
  Bearer tokens from `POST /token` are not renewed.
- Sign-up and log-in forms that fail validation are shown again with an error,
  and the log-in page gives the same generic message for any failure.
- Failed logins are rate-limited, for `POST /login` and `POST /token` alike: 5
  failures for the same username from the same address, or 20 from one address,
  within 15 minutes block that address (HTTP 429 with a `Retry-After` header).
  A blocked attempt is refused before the password is checked, whether or not the
  username exists, so the limit reveals nothing about accounts. It is per client, so
  one person cannot lock another out, and a successful login clears that
  client's failures. The counts are stored in the `login_failures` table, so every
  worker shares them. Behind a reverse proxy, start uvicorn with the proxy's
  address in `--forwarded-allow-ips`; otherwise every client looks like the proxy.
  The limits are in [api/config.py](api/config.py).
- Accounts have a `disabled` flag. Disabled accounts can still log in and use
  their account page.

## Roles

Every account is either a `driver` or an `admin`.

- **Sign-up creates drivers only.** The sign-up form has no role field, and a
  `role` value added to the request is ignored.
- **Admins are created from the command line**, never through the website:

  ```bash
  uv run python -m utils.create_admin USERNAME            # new admin, prompts for the password
  uv run python -m utils.create_admin USERNAME --promote  # make an existing user an admin
  ```

  The password is typed at a hidden prompt, not given as an argument, and
  follows the same rules as sign-up. An existing username is refused unless you
  pass `--promote`, which changes only the role and keeps their password. It
  first asks `Promote 'alice' (driver) to admin? [y/N]` and changes nothing
  unless you answer `y` or `yes`; add `--yes` to skip the question in scripts.
- The role is read from the database on every request, not from the login
  token, so changing it takes effect immediately.
- `get_current_admin` and `get_current_driver` in [api/auth.py](api/auth.py)
  return 403 for the wrong role; they are ready for the admin and driver
  features.
- Schema changes are versioned SQL files in `db/migrations/`. Apply them with
  `uv run python -m utils.migrate_db`. Application startup and `create_admin`
  never create or alter tables.

## Ride requests

An admin creates a ride request on the dashboard at `/admin`. Each ride request has:

| Field | Rules |
| --- | --- |
| Pickup location | Required, up to 200 characters |
| Drop-off location | Required, up to 200 characters |
| Pickup date and time | Required, a local date and time without a time zone (the form uses a browser date-time picker) |
| Notes | Optional, up to 1024 characters |
| Status | Not on the form: a new ride request is `open`. It can later be `taken` (by a driver, recorded with who and when) or `cancelled` |

Leading and trailing spaces are trimmed. The ride is also stored with the id of
the admin who created it. The dashboard lists all ride requests, earliest pickup
first, with a Status column: an `open` ride, a `taken` ride with the driver who took it, or a `cancelled` ride. Nothing changes a ride's status yet; taking and cancelling come next.

- `GET /admin` and `POST /admin/rides` are for admins only. Logged-out visitors are
  redirected to `/login`, and drivers get a 403.
- Ride requests are created only through the HTML form with CSRF protection;
  there is no JSON route for writing them.
- An invalid submission shows the dashboard again with an error and keeps what
  was typed. Nothing is stored.
- The pickup time is not checked against the current time, so a time in the past
  is accepted.

## HTTP API

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/api/health` | Health check |
| `POST` | `/token` | OAuth2 password login; returns a bearer access token |
| `WS` | `/ws` | WebSocket endpoint for logged-in users; sends `ride_created` and `resync` events |

`/api/info` and `/api/get_jobs` from the earlier version no longer exist.

## WebSocket

`/ws` accepts a connection only from a logged-in user, using the `auth_token`
cookie, and only from this site's own pages: anyone else is refused (the
handshake is closed with code 1008, which browsers see as an HTTP 403). The
`Origin` header that browsers send must have the same host as the `Host` header
of the request (the scheme is ignored, since a TLS proxy changes it), or be
listed in `ws_allowed_origins`; a page on another site therefore cannot open the
stream with a visitor's cookie. Clients that send no `Origin` header, such as
scripts, are not browsers and only need the cookie. If a reverse proxy rewrites the
`Host` header, add the public origin (for example `https://jobhub.example.com`)
to `ws_allowed_origins`. It keeps the connection open and ignores anything
the client sends. The connection is closed with code 1008 and the reason
`Session expired` when the login token expires, so a client should reload the
page, which renews or redirects to the login page, instead of reconnecting
blindly.

**Events across workers.** Each worker process keeps its own clients in memory
(`ConnectionManager` in [api/ws.py](api/ws.py)), so an event has to reach every
worker. [api/events.py](api/events.py) does this with PostgreSQL `LISTEN/NOTIFY`,
without adding another service: a route calls `publish_event(connection, event)`
(a small JSON object such as `{"type": "ride_created", "id": 7}`; it is delivered
when the transaction commits, and not at all on a rollback), and every worker,
including the sender, runs a listener that passes each event to
`manager.broadcast`, which sends it to that worker's clients. The listener has its
own database connection, reconnects with a growing delay when it drops, and sends
the event `{"type": "resync"}` after a reconnect, because notifications that
arrive while it is disconnected are lost; a client should reload its data when it
receives `resync`. It works with any number of workers (`fastapi run --workers 4`).

**Events sent today**

| Event | When | Meaning for a client |
| --- | --- | --- |
| `{"type": "ride_created", "id": N}` | An admin creates a ride request | Fetch or add ride `N`. Only the id is sent, never the ride's details. |
| `{"type": "resync"}` | A worker's listener reconnected to the database | Events may have been missed; reload the data. |

Every connected, logged-in client receives them, admins and drivers alike.
Limiting them to eligible drivers comes with the driver feed, once "eligible" is
defined. There is no read endpoint or driver page to act on the events yet.

## Tests

First copy any missing Docker credential variables from `.env.example` into the
existing `.env`; do not replace the file because it also holds Neon values. Then
start the isolated test database:

```bash
docker compose up -d --wait
uv run pytest -q
```

`tests/test_auth.py` covers the account code: password hashing, user creation,
authentication, tokens, roles, the `create_admin` tool, the current-user
dependencies, the sign-up, log-in and log-out routes, the account page, `/token`
and `/api/health`.

`tests/test_events.py` covers publishing events and the listener, including a dropped connection.

`tests/test_ratelimit.py` covers the login rate limit and the `Secure` cookie setting.

`tests/test_rides.py` covers ride request storage and the admin dashboard: access
control, creating a ride, validation and CSRF.

Test setup is in `tests/conftest.py`. It applies migrations, opens one shared
connection pool for the run, and truncates application tables before each test.
`tests/helpers.py` provides the test mixins and safe result helpers. Tests that
differ only by input use `pytest.mark.parametrize`.

All test modules run migrations and then truncate the tables in the Docker
PostgreSQL `jobhub_test` database. Start it with `docker compose up -d --wait`.
Set `[database] test_url` in `config.ini` or `TEST_DATABASE_URL`; the database
name must end in `_test`. `tests/conftest.py` rejects unsafe test database names
and overrides both `DATABASE_URL` and `DATABASE_URL_UNPOOLED` for the test
process.

Run targeted checks with:

```bash
uv run pytest tests/test_auth.py
uv run pytest tests/test_auth.py::LoginRouteTests
uv run pytest -k "rate or origin"
uv run ruff check
uv run ty check
```

## Documentation guide

- This file is the user-facing source of truth for setup, operation, behavior,
  and validation.
- [utils/README.md](utils/README.md) documents the migration and admin command
  line tools.
- [AGENTS.md](AGENTS.md) contains implementation rules and invariants for
  coding agents.
- [TODO.md](TODO.md) is the active feature and hardening backlog.
- [CHANGELOG.md](CHANGELOG.md) records completed and historical changes.

## Project layout

```text
api/
  main.py      FastAPI app setup: CSRF, error handlers, middleware, routers, static files
  pages.py     Router for the landing, sign-up, log-in, log-out and account pages
  admin.py     Router for the admin dashboard and ride request form
  endpoints.py Health check and token endpoint
  ws.py        WebSocket endpoint and ConnectionManager
  events.py    Events shared between workers with PostgreSQL LISTEN/NOTIFY
  auth.py      Password hashing, JWT tokens, user lookup and creation, role checks
  rides.py     Ride request storage (create and list)
  ratelimit.py Failed-login counting and blocking
  config.py    Shared settings: paths, templates, cookie, token and CSRF values
  migrations.py Explicit versioned schema migration runner
  db.py        PostgreSQL application connection pool and request dependency
  forms.py     Sign-up, log-in and ride request form models, CSRF form helpers, and the signup/login page helper
utils/
  create_admin.py  Command-line tool to create or promote an admin (see utils/README.md)
  migrate_db.py    Apply pending SQL migrations through the direct Neon URL
  README.md        Tool documentation for Neon and the test database
tests/         Backend tests
ui/
  templates/   Jinja2 page templates
  static/      CSS and icons (browser JavaScript will live here)
config.ini          Local auth settings and optional database URLs (not committed)
config.ini.example  Template for config.ini
.env                Docker variables or Neon-pulled environment values (not committed)
.env.example        Template for the local Docker variables
.neon               Linked Neon organization, project and branch (not committed)
neon.ts             Neon service and branch-policy configuration
package.json        Node dependencies for Neon's TypeScript configuration tooling
package-lock.json   Locked versions of those Node dependencies
compose.yaml   Isolated PostgreSQL service for tests only
db/migrations/ Versioned application schema SQL
```

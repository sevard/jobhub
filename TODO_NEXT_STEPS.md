# What would be the next steps

Answer given on 2026-10-11 (main at 5eb6f06). The checklist version is in
[TODO.md](TODO.md).

## 1. Finish the core feature (drivers taking rides)

1. **Ride statuses** in `api/db.py`.
   - The `available` boolean can't express open, taken, or cancelled by the admin.
   - Add a `status` column (`open`, `taken`, `cancelled`) plus `taken_by` and `taken_at`.
   - This needs a database recreate (`docker compose down -v`), since there are no migrations.
2. **Ride read endpoint** that requires login and returns 401 otherwise. AGENTS.md
   calls it `GET /api/get_jobs`, which is the old job-board name. Use
   `GET /api/rides` and update the doc.
3. **Driver page with a live feed**, plus take and cancel (HTML forms with CSRF, as
   AGENTS.md requires).
   - Taking must be one atomic statement (`UPDATE ... WHERE status = 'open' RETURNING`)
     so two drivers can't take the same ride.
   - A driver can cancel only their own ride, which returns it to `open`.
4. **Broadcast over `/ws`.** After each change is committed, send an event through
   `manager`. This is the first real use of the login check on `/ws`.
5. **Admin edit and cancel** on the dashboard, with the same broadcast.

## 2. Decision needed first

AGENTS.md says to "limit visibility to eligible drivers", but nothing defines
eligible. Options:

- every driver;
- a per-driver flag set by the admin;
- by area or vehicle type.

This affects both the schema and who receives each event, so settle it before
step 3. The simplest start is every non-disabled driver, with the filter kept in
one function.

## 3. Hardening and operations (can be done in parallel)

- **Multi-process broadcasts:** `ConnectionManager` is in memory, so it only works
  with one worker. PostgreSQL `LISTEN/NOTIFY` fits, since Postgres is already
  running, and avoids adding Redis.
- **CSRF secret:** `CSRF_SECRET` falls back to a random value per start, so forms
  break after a restart or across workers. Move it into `config.ini`.
- **Cookie and login:** add the `Secure` flag when serving over HTTPS, and
  rate-limit login attempts. The login check currently hashes a password for every
  attempt.
- **WebSocket Origin check:** reject cross-origin handshakes.
- **Friendly database errors:** an unreachable database currently shows a
  `PoolTimeout` traceback, including in `create_admin`.
- **Tooling:** add `ruff` and a type checker as dev dependencies, per the fastapi
  skill. `ruff` is currently run through `uvx`.
- **Docker for the app itself:** a `Dockerfile` and an `app` service in
  `compose.yaml`. `utils/HOWTO.md` already notes how this would change the admin
  tool's host.
- **Migrations (Alembic):** worthwhile once there's data you don't want to wipe;
  the statuses change in step 1 is a good point to start.

## 4. Housekeeping

- **Small leftovers:**
  - the `pyproject.toml` description still says "lightweight";
  - `favicon_io.zip` is unused;
  - `site.webmanifest` points at icon paths that would 404;
  - `ui/templates/index.html` vs `home.html` naming is confusing.

## Suggested next slice

Steps 1 to 4 under "Finish the core feature" (statuses, read endpoint, driver page
with take and cancel, broadcast), treating every active driver as eligible. That
gives the working end-to-end flow the README describes.

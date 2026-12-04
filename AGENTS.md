# AGENTS.md

## Project

Reptile Keeper — self-hosted, mobile-first reptile husbandry tracker. FastAPI + Jinja2/HTMX (no SPA), SQLite, Docker. `PLAN.md` is the authoritative architecture doc (milestones M1–M7, directory tree, verification criteria) — read it before structural work.

**Current state: all milestones M1–M7 complete** (foundation & auth; enclosures/reptiles/photos; feeder inventory & feedings; weights & sheds; schedules/reminders + APScheduler alert engine; HA sensors, entity mapping & history cache; dashboard & hardening). We are in pre-v1.0.0 revision work — a few fixes/adjustments before tagging the release.

## Commands

> **Host environment**: this host is Fedora Linux — no `docker` and no host `node` are installed. All container builds and tests must use `podman` / `podman compose` (rootless). Tailwind is compiled inside the Dockerfile's Node build stage; never install Node on the host.

- `podman compose up -d --build` — build + run; app at `http://localhost:8085` (container port 8080)
- `npm run build` — build Tailwind (`src/css/input.css` → `app/static/css/app.css`, gitignored, baked into image)
- `npm run watch` — Tailwind watch while iterating on templates
- Container startup runs `alembic upgrade head` then `uvicorn app.main:app --host 0.0.0.0 --port 8080` (non-root user `keeper`)
- **Git**: always `git push` after committing — local `main` regularly runs ahead of `origin/main`, and pushed history is part of "done".

> **Podman compose quirk**: `up --build` builds the new image but does **not** recreate an already-running container — it keeps serving the old image (stale routes, 404s on new endpoints). After building, always `podman compose down && podman compose up -d` (or pass `--force-recreate`). Related: the entrypoint is `sh -c` and doesn't forward signals, so `down` takes ~10s (SIGTERM ignored, then SIGKILL).

## Testing

No test suite exists yet. Planned approach (PLAN.md): pytest for API-level tests, Playwright for the 3 critical mobile flows. There is no lint/typecheck config committed — don't assume one.

## Conventions that are easy to get wrong

- **Schema**: `schema.sql` is the reference design. Real schema changes go through Alembic migrations (the container runs `alembic upgrade head` on boot); never hand-edit `keeper.db`.
- **Tailwind**: adding utility classes to templates requires a CSS rebuild (`npm run build` / image rebuild) or the styles won't exist. Content scan covers only `app/templates/**/*.html` and `app/static/js/**/*.js`.
- **No CDN**: HTMX, Alpine.js, Chart.js are served from the image; never reference CDNs in templates.
- **Time**: all timestamps stored UTC; rendered in the viewer's timezone via `TZ` env (default `America/Toronto`). Don't store or compare local time.
- **Auth**: signed session cookies (itsdangerous), not JWT. Passwords hashed with argon2id. Roles: `admin` / `keeper` / `viewer`.
- **Data**: all state lives in `./data` → `/data` (`keeper.db` + `photos/`). Backups = copy that directory; nothing else to persist.
- **Env**: `ADMIN_EMAIL`/`ADMIN_PASSWORD` only bootstrap the first admin when the DB has zero users. `SECRET_KEY` signs session cookies (regenerate with `openssl rand -hex 32`). `ALLOW_REGISTRATION=false` by default — admin creates accounts.
- **Home Assistant**: integration token is Fernet-encrypted at rest; HA reads are cached in `ha_cache` and page loads must never call HA directly.
- **HA sensor `sensor.itc_308_wifi`**: iTherm ITc308 thermostat for the enclosure heat lamps, powered through a smart plug on an 8 PM–8 AM schedule. It is unplugged overnight, so its history has a ~12h nightly gap (~01:00–13:00 UTC, 8 PM–8 AM local) — by design, not a fault. If the ambient temp drops too low, the thermostat re-connects the plug, so data can resume early on cold nights.

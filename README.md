# OpenHusbandry

Self-hosted, mobile-first reptile husbandry tracker. An open-source, self-hosted alternative to Husbandry Pro.

Keep track of enclosures, reptiles, feeder inventory, feedings, weights, sheds and health events — with recurring schedules, in-app alerts, and optional [Home Assistant](https://www.home-assistant.io/) sensor integration (temperature/humidity tiles per enclosure).

Built with FastAPI + Jinja2/HTMX (no SPA), SQLite, and Tailwind. All frontend assets (HTMX, Alpine.js, Chart.js, CSS) are baked into the image — no CDN dependencies.

## Features

- **Enclosures & reptiles** — profiles, photos, per-reptile timeline
- **Feeder inventory** — items, sizes, stock with low-stock thresholds; logging a feeding atomically deducts stock
- **Care logs** — feedings, weights with growth chart, sheds, fecals, vet visits
- **Schedules & alerts** — recurring tasks (feedings, substrate, health checks); a background scheduler raises alerts when tasks are missed, plus low-stock and sensor alerts
- **Dashboard** — open alerts, tasks due today / overdue (with one-tap "mark done"), enclosure temperature/humidity overview, low-stock summary, recent activity, quick actions
- **Home Assistant** — encrypted long-lived access token, sensor mapping per enclosure, cached readings so page loads never block on HA
- **Roles** — `admin` (everything, incl. backups and user management), `keeper` (full care entry), `viewer` (read-only)
- **Backups** — admin-only page with WAL-safe, consistent snapshots (see [Backups](#backups))

## Quickstart

Works with Docker or Podman (rootless on Fedora/RHEL is fine).

```sh
git clone <repo> && cd openhusbandry
cp .env.example .env        # optional — or edit docker-compose.yml directly
# in .env or docker-compose.yml, set:
#   ADMIN_EMAIL / ADMIN_PASSWORD  (first-boot admin only)
#   SECRET_KEY                    (openssl rand -hex 32)
podman compose up -d --build   # or: docker compose up -d --build
./scripts/install-updater.sh   # optional — enables "Update now" + auto-updates
```

Open http://localhost:8085 and log in with the admin credentials. The admin account is created **only on the very first boot** (empty database) and afterwards the env vars are ignored — create other accounts under Settings → Users.

The updater step is optional but recommended: it lets you update from **Settings → System** and — once you flip the *Automatic updates* toggle there — install new releases hands-off. The installer adapts to your host's init system (systemd user service, OpenRC service on Alpine, or a plain background process where neither exists) and detects your container runtime (podman or docker) automatically, so the same script works everywhere. See [Auto-update](#auto-update-host-watcher) for the details.

> **Podman note:** `podman compose up --build` builds the image but does *not* recreate an already-running container — it will keep serving the old image. After a rebuild, run `podman compose down && podman compose up -d` (or add `--force-recreate`).

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `TZ` | `America/Toronto` | Viewer timezone for rendering. All timestamps are stored in UTC and converted for display. |
| `DATA_DIR` | `/data` (compose) | Directory holding `keeper.db`, `photos/`, and the Home Assistant encryption key (`ha_encryption.key`). In compose this is the `./data` bind mount. |
| `ADMIN_EMAIL` | — | One-time admin bootstrap; only read on first boot when the DB has zero users. |
| `ADMIN_PASSWORD` | — | One-time admin bootstrap; same as above. |
| `SECRET_KEY` | `insecure-dev-key` | Signs the session cookies (itsdangerous). **Set a real value** in production: `openssl rand -hex 32`. Rotating it logs everyone out. |
| `ALLOW_REGISTRATION` | `false` | When `true`, the public register page is enabled. Default: admins create accounts manually. |

Passwords are hashed with argon2id. Sessions are signed cookies (no JWT).

## Deployment notes

- **Ports** — compose maps host `8085` → container `8080`. Change the left side to repoint.
- **Data** — all state lives in `./data` → `/data` (`keeper.db`, `photos/`, and `ha_encryption.key`). Nothing else is persisted. Backups = copy that directory (or use the in-app backup page).
- **Schema changes** — the container runs `alembic upgrade head` on boot, then starts uvicorn. Never hand-edit `keeper.db`.
- **Non-root** — the app runs as the unprivileged `keeper` user (uid 10001) inside the image.
- **Health check** — `GET /healthz` (wired into the compose healthcheck) returns 200 when the app is up.
- **Reverse proxy** — point nginx/Caddy at the container port. The app itself is plain HTTP; put TLS in front. Set `X-Forwarded-For` if you need per-IP login throttling behind the proxy.

## Auto-update (host watcher)

Updates are performed by a small **host-side watcher** (`scripts/host-updater.sh`) that runs *outside* the app container, so an update can restart the container without the watcher killing itself mid-update. It handles two flows:

- **Manual** — Settings → System → **Update now** writes `data/.update-requested`; the watcher picks it up, resets the checkout to `origin/main` (`git fetch` + `git reset --hard`, so local drift can never block an update), then runs the container runtime's compose `down` + `up -d --build`, and the app comes back on the new version. Progress is tailed live in the Settings page.
- **Automatic** — with **Settings → System → Automatic updates** enabled, the watcher also checks GitHub Releases every 6h and installs a newer version on its own. The setting is stored in `data/.update-config`; **if that file is missing, auto-update is off** (fail safe) and only manual "Update now" works.

### Installing the watcher

```sh
./scripts/install-updater.sh
```

The installer detects the host's init system and picks the matching mechanism — no configuration needed:

- **systemd hosts** — installs `openhusbandry-updater.service` as a **systemd user service** and enables lingering, so it keeps running after you log out.
- **OpenRC hosts (Alpine)** — installs `/etc/init.d/openhusbandry-updater` as a system service (installed via `sudo`/root, runs as your user), adds it to the `default` runlevel, and starts it right away. Manage it with `rc-service openhusbandry-updater {start|stop|status|restart}`.
- **Neither present** — falls back to a `nohup` background process for the current session, with a warning that it won't survive a reboot.

Everything else is auto-detected:

- **Repo location** is derived from the script's own path (no hardcoded `/opt/...`).
- **Runtime** is detected at startup — podman is preferred, docker is the fallback — and every compose/file operation adjusts accordingly. File writes into `data/` (which is owned by the container runtime, not your host user) go through `podman unshare` on podman hosts, or a throwaway alpine container on docker hosts.
- On systemd, the unit uses `KillMode=mixed`, so restarting the watcher never takes down the app container's port forwarding.

Logs go to `data/update.log` (viewable in Settings → System). Service-level output goes to `journalctl --user -u openhusbandry-updater.service` on systemd hosts, or `/var/log/openhusbandry-updater.log` on OpenRC hosts.

## Backups

All app state lives in the `data/` directory. Two ways to back it up:

### In-app (Settings → Backups, admin only)

`GET /settings/backup/download?format=db` — a standalone `.db` snapshot.

`GET /settings/backup/download?format=zip` — a `.zip` with the database snapshot, **every file in `photos/`**, and the Home Assistant encryption key (`ha_encryption.key`) when present — a complete copy of all app state.

Each download is a fresh, consistent point-in-time snapshot taken with SQLite's `VACUUM INTO`, which is WAL-safe: the live database is never locked or modified while you download, so the app keeps serving normally.

### Restoring

1. Stop the app: `podman compose down` (or `docker compose down`)
2. For a `.zip`: extract and replace the whole `data/` directory with its contents.
   For a `.db`: copy it over `data/keeper.db` (any `-wal`/`-shm` sidecars should be removed first).
3. Start the app again: `podman compose up -d` (or `docker compose up -d`)

Keep a backup somewhere *outside* the app volume — if the host disk dies, a backup stored in the same directory is gone with it. A simple cron like this keeps a rolling copy:

```sh
curl -f -o ~/backups/openhusbandry-$(date +%Y%m%d).zip \
  "http://localhost:8085/settings/backup/download?format=zip"
```

(…with a session cookie, or script against the API — the endpoint is admin-only.)

## Home Assistant integration

Settings → Home Assistant: enter your HA base URL and a long-lived access token (stored Fernet-encrypted at rest), test the connection, then map temperature/humidity entities to enclosures. A background poller caches the latest state plus a 7-day history; pages always read from the cache, so a downed HA never slows the app down (you'll see cached values with an offline banner).

## Development

- **Run:** `podman compose up -d --build` (or `docker compose up -d --build`) — app at http://localhost:8085
- **CSS:** Tailwind is compiled in the Dockerfile's Node stage. There is no host-side build dependency; just rebuild the image. (Locally: `npm run build` writes `app/static/css/app.css`, which is gitignored and baked into the image.)
- **Time:** everything is stored in UTC (`YYYY-MM-DDTHH:MM:SS.mmmZ` text) and rendered in `TZ`. Don't store or compare local time.
- **Testing:** no committed test suite yet (planned: pytest at the API level + Playwright for the critical mobile flows).

## Repository layout

```
app/
  main.py            # FastAPI app, dashboard, error pages, HA banner middleware
  models.py          # SQLAlchemy models
  auth.py            # session cookies, argon2id, role dependencies, flash
  config.py          # env-var settings
  database.py        # engine/session
  timeutil.py        # UTC storage ↔ local rendering helpers
  scheduler.py       # APScheduler loop: due tasks, missed-due alerts
  ha.py              # HA client + poller (token encrypted, reads cached)
  routers/           # auth, backup, bulk, care_logs, enclosures, feeders,
                     # feedings, ha, reptiles, schedules, alerts
  templates/         # Jinja2 templates (light theme, mobile-first)
  static/            # vendored HTMX/Alpine/Chart.js + built Tailwind CSS
alembic/             # migrations (run automatically at boot)
data/                # runtime data (gitignored): keeper.db + photos/
```

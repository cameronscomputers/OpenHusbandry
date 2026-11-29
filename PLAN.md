1. Recommended Tech Stack
LAYER
CHOICE
WHY IT FITS A SINGLE-CONTAINER HOMELAB APP
Language/Runtime
Python 3.12 + FastAPI
Async-friendly (matters for HA HTTP calls), typed, tiny footprint (~60–100 MB RAM), and it gives you a clean JSON API "for free" — useful for the HA integration and any future mobile client.
ORM / Migrations
SQLAlchemy 2.0 + Alembic
Clean, versioned schema evolution. No schema drift when we iterate milestones.
Database
SQLite (WAL mode), single file
Single-node app, one user at a time in practice. WAL gives safe concurrent reads during the HA poller writes. The entire app state is one file + one photos folder → backup = copy a directory. SQLite handles a 200+ reptile collection for decades of logs without breaking a sweat.
Frontend
HTMX + Alpine.js + Tailwind CSS + Chart.js
Mobile-first, no SPA framework, no client-side state to desync. HTMX makes "log a feeding in 3 taps at the rack" trivially fast (progressive enhancement, works offline-ish, tiny JS). Tailwind gives a responsive design system. Chart.js handles weight/growth and T/R history charts with ~20 KB.
Auth
Email/password (argon2), signed session cookie, 3 roles (admin/keeper/viewer)
You asked for per-user accounts. Session cookies (signed, not JWT) are simpler and safer for a LAN app — no token storage to leak. Roles keep future multi-keeper use free.
Background jobs
APScheduler (in-process)
Polling HA sensors, evaluating reminders, firing HA notify alerts — no separate worker container, no Redis, no queue. One process, one container.
Packaging
Docker (multi-stage build) + Docker Compose
Node stage precompiles Tailwind into static CSS (no CDN dependency at runtime), Python slim stage runs the app as a non-root user. One service, one volume.


Rejected alternatives, briefly: React/Vite — more build complexity and JS bundle size for zero benefit here; the UI is forms + tables + charts, HTMX's home turf. Postgres — only worth it if you later need multi-writer or multi-node; SQLite + a documented export makes migration painless later. Next.js — same SPA trade-offs as React, plus a heavier runtime.

Runtime shape: one container, 8080:8080, one bind-mounted (or named) volume at /data containing keeper.db and photos/. Healthcheck via FastAPI /healthz.

3. Home Assistant Integration Design
Principle: HA is the source of truth for sensor history; the app never re-stores it. The app only caches latest state (for fast page loads) and short windows of history (for 24h/7d sparklines), always with an explicit "full history in HA" escape hatch.

Data flow:
APScheduler (every poll_interval, default 120s)
  → GET /api/states  (all entities in one request, ~few KB)
  → parse: for each active ha_entity_mappings row
        state numeric? → upsert ha_latest_readings cache (in-memory + small SQLite table)
        entity state 'unknown'/'unavailable'? → mark stale, don't write
  → GET /api/history/period_start/<entity_id>?start_time=<now-7d>&end_time=now&minimal_state_types
        (chunked to ~20 entities per poll cycle to stay polite) → cache 7-day sparkline points
  → set ha_settings.last_sync_at; on HTTP failure: set last_error, raise ha_offline alert (deduped)

Why this is safe and fast:

Page loads never touch HA. The enclosure/reptile pages read the cache table + in-memory dict. Worst case you see a reading ≤ poll_interval old, labeled with a "last updated 2 min ago" timestamp — and a red "HA offline" banner if sync fails.
One bulk /api/states call replaces N per-entity calls — no rate-limit pressure, no N+1.
History is chunked (a few entities per poll interval) so a big setup never triggers a burst; the 7-day sparklines populate progressively within an hour of adding a sensor.
Numeric coercion + staleness handling: non-numeric states are ignored; unavailable sensors show "—" and can trigger an optional alert.
Token security: the long-lived token is Fernet-encrypted at rest (key generated on first boot, stored in the volume, 0600), sent only over your LAN, never rendered in the UI (masked ••••••••a1b2), and the entity browser API only ever returns entity_id + state for sensors — no config or scene exposure.
Mapping UX (you chose "map later"): Settings → HA page has (1) URL + token entry with a test connection button that validates the token and reports HA version, (2) an entity browser — a searchable, filterable list of all sensor.* entities from your HA (grouped by area/device, showing current state + unit) so you can map by browsing instead of typing IDs, (3) a drag/click-to-assign "entity → enclosure + kind (temp/humidity)" table with per-mapping active toggles.
Notifications (your chosen delivery channel): the same encrypted credential + base URL are reused. ha_settings.notify_service holds the target service (e.g., notify.mobile_app_your_phone, discovered by listing /api/services and filtering notify.*). The alert engine POSTs {"service": <service>, "data": {"title": "…", "message": "…", "tag": <dedupe_key>}} — the tag field is critical: HA mobile notifications dedupe/replace by tag, so "Low stock: Medium Rats" updates in place instead of spamming you hourly. HA offline or notify failure degrades gracefully to in-app-only (the alerts table is the source of truth either way).

Failure modes: HA down → poller logs, sets last_error, raises one deduped ha_offline alert, retries silently; UI shows cached values with stale timestamps. Bad token (401) → surfaced in Settings with a clear "token rejected" state, no polling loop.

4. Phased Build Plan
Each milestone is independently demoable and testable. Tests = Pytest (API-level) + Playwright for the 3 critical mobile flows.

M1 — Foundation & Auth (est. 1–2 days)
Repo scaffold (FastAPI + SQLAlchemy + Alembic + HTMX/Tailwind multi-stage Dockerfile + Compose with /data volume), app shell (responsive nav, dark mode), user system: admin bootstrap via env var (first boot creates admin from ADMIN_EMAIL/ADMIN_PASSWORD), register/login/logout, role-gated routes, password change. Verify: fresh docker compose up → create admin → second user registers → viewer can't edit.

M2 — Profiles: Enclosures, Reptiles, Photos
CRUD for enclosures and reptiles, photo upload (server-side resize, stored in /data/photos), reptile detail page with timeline skeleton. Verify: add enclosure + 3 reptiles with photos on a phone; photo survives container rebuild from volume.

M3 — Feeder Inventory & Feedings
Feeder items/sizes/stock CRUD, restock flow, low-stock threshold + first alerts rows, feeding form with atomic stock deduction (same transaction), "refused" doesn't deduct, stock ledger. Verify: restock 20 pinkies, log 2 feedings, stock = 18, ledger shows both movements; low stock fires alert.

M4 — Weights & Sheds/Health
Weight entry + Chart.js growth chart (gram trend, delta since hatch, %/week), event logging (shed pre/complete/incomplete with difficulty & duration, substrate, fecal, vet) on the reptile timeline. Verify: chart renders 10 weights; shed log appears in timeline with correct ordering.

M5 — Schedules, Reminders & HA Notify
Schedule CRUD (feeding/substrate/health cadences), APScheduler loop evaluating next_due_at → missed-due alerts, feeding completion auto-advances the schedule + records schedule_runs, HA notify push with tag-dedup (mocked first, live second). Verify: set a 2-day feeding schedule, fast-forward, get alert in-app + (mocked) HA push; logging a feeding advances next_due_at.

M6 — Home Assistant Sensors & Mapping
HA settings (encrypted token, test connection), entity browser + mapping UI, poller with latest-state + 7-day sparkline cache, T/R tiles on enclosure & reptile pages with "last updated" + offline banner. Verify: map 2 sensors, page shows live values within one poll interval; killing HA shows cached values + offline banner, no page slowdown.

M7 (small, post-M6) — Dashboard & Hardening
Home dashboard (due-today list, low-stock panel, enclosure T/R overview), data export (CSV/JSON), backup notes, README with install/migration docs, final mobile pass. Verify: full teardown/rebuild of the container with volume intact loses nothing.

Directory Tree:

reptile-keeper/                      # placeholder name — rename per your answer #5
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── .env.example
├── .gitignore
├── README.md
├── requirements.txt
├── package.json
├── tailwind.config.js
├── .data/                           # local dev data (SQLite + photos) — gitignored
│   ├── keeper.db
│   └── photos/
├── alembic.ini
├── alembic/
│   ├── env.py
│   └── versions/
└── app/
    ├── __init__.py
    ├── config.py                    # settings (env vars, TZ)
    ├── database.py                  # engine/session (SQLite WAL, /data)
    ├── security.py                  # argon2 hashing, session cookie
    ├── models.py                    # SQLAlchemy 2.0 mapped tables (full M1–M6 schema)
    ├── main.py                      # FastAPI app, middleware, bootstrap, /healthz
    ├── deps.py                      # auth dependency (current_user, require_role)
    ├── routers/
    │   ├── __init__.py
    │   └── auth.py                  # login / logout / registration / password
    ├── schemas.py                   # Pydantic request/response models
    └── templates/                   # Jinja2 + HTMX partials
        ├── base.html
        ├── login.html
        └── account/
            ├── me.html
            ├── change_password.html
            ├── new_user.html
            └── reset_password.html

# Reptile Keeper

Self-hosted, mobile-first reptile husbandry tracker. (Open-source Husbandry Pro alternative.)

## Quickstart

1. `cp .env.example .env` and set `ADMIN_EMAIL` / `ADMIN_PASSWORD` / `SECRET_KEY` (`openssl rand -hex 32`)
2. `docker compose up -d --build`
3. Open http://localhost:8085 and log in with the admin credentials

## Data

Everything lives in `./data` (SQLite DB + photos). Backup = copy that directory.

## Notes

- Frontend: HTMX + Alpine.js + Tailwind (built at image-build time; no CDN)
- All times stored in UTC, rendered in `TZ` (default America/Toronto)

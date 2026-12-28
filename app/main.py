"""OpenHusbandry — FastAPI application entry point."""
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .auth import (
    ALL_KEEPERS_COOKIE,
    FLASH_COOKIE,
    Redirect,
    SESSION_MAX_AGE,
    bootstrap_admin_session,
    get_all_keepers,
    get_current_user,
    get_flash,
    sign_flash,
)
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import APP_VERSION, get_settings
from .database import SessionLocal, engine, get_db
from .ha import sensor_sort_key
from .models import (
    Alert,
    Base,
    BulbChange,
    Enclosure,
    Event,
    FeederItem,
    FeederSize,
    FeederStock,
    Feeding,
    HACache,
    HAEntityMapping,
    HASettings,
    Reptile,
    Schedule,
    User,
)
from .scoping import can_edit, schedule_visible_ids, visible_ids
from .timeutil import format_local_date, local_today, local_tz, utc_to_local_date
from . import scheduler
from .routers import activity as activity_router
from .routers import alerts as alerts_router
from .routers import auth as auth_router
from .routers import backup as backup_router
from .routers import bulk as bulk_router
from .routers import care_logs as care_logs_router
from .routers import email_settings as email_settings_router
from .routers import enclosures as enclosures_router
from .routers import feeders as feeders_router
from .routers import feedings as feedings_router
from .routers import ha as ha_router
from .routers import importer as importer_router
from .routers import push as push_router
from .routers import reptiles as reptiles_router
from .routers import schedules as schedules_router
from .routers import system as system_router
from .routers import updates as updates_router

settings = get_settings()
# Surface app-level logs (e.g. the scheduler's check summaries) in container
# stdout — uvicorn only configures its own loggers.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
Base.metadata.create_all(engine)  # safety net; alembic upgrade head runs at boot

# Shared templates instance: every router and this module use the SAME
# Jinja2Templates object (and therefore the same Environment) from
# app/jinja.py, where the fmt_date / fmt_datetime filters are registered.
# Per-module instances would each have their own Environment and the filters
# would be missing — base.html uses them, which would 500 every page.
from .jinja import _parse_stored, templates  # noqa: E402


def _load_ha_status():
    """One-row PK read (id=1) feeding the global HA offline banner."""
    with SessionLocal() as session:
        return session.get(HASettings, 1)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    admin = bootstrap_admin_session()
    if admin is not None:
        print(f"[boot] created initial admin {admin.email}", flush=True)
    scheduler.start()
    yield
    scheduler.stop()


app = FastAPI(title=settings.app_name, lifespan=lifespan)


@app.middleware("http")
async def ha_status(request: Request, call_next):
    # Stash HA settings on the request so base.html can render the offline
    # banner on every page. The sync SQLite read runs in the threadpool and
    # never calls HA.
    if not request.url.path.startswith(("/static/", "/photos/")):
        request.state.ha = await run_in_threadpool(_load_ha_status)
    return await call_next(request)


async def _redirect_handler(request: Request, exc: Redirect) -> RedirectResponse:
    """Bounce raised by require_* dependencies (303 See Other).

    If the exception carries a flash message (e.g. a viewer hitting a write
    path), set the flash cookie on the redirect so the landing page shows it.
    """
    if exc.flash:
        response = RedirectResponse(exc.url, status_code=303)
        response.set_cookie(
            FLASH_COOKIE, sign_flash(exc.flash), max_age=60, httponly=True, samesite="lax"
        )
        return response
    return RedirectResponse(exc.url, status_code=303)


async def _http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> Response:
    """Clean, theme-matched 4xx/5xx pages instead of Starlette's plain text.

    API-style JSON clients get the stock JSONResponse; browser requests get a
    small HTML page (404/500 only — other codes keep the JSON body).
    """
    if request.headers.get("accept", "").startswith("application/json"):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    if exc.status_code == 404:
        template = "404.html"
    elif exc.status_code >= 500:
        template = "500.html"
    else:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    return templates.TemplateResponse(
        request,
        template,
        {"settings": settings, "error_code": exc.status_code},
        status_code=exc.status_code,
    )


app.add_exception_handler(Redirect, _redirect_handler)
app.add_exception_handler(StarletteHTTPException, _http_exception_handler)

app.mount("/static", StaticFiles(directory="app/static"), name="static")
app.mount("/photos", StaticFiles(directory=settings.photos_dir), name="photos")
app.include_router(activity_router.router)
app.include_router(auth_router.router)
app.include_router(backup_router.router)
app.include_router(bulk_router.router)
app.include_router(care_logs_router.router)
app.include_router(email_settings_router.router)
app.include_router(enclosures_router.router)
app.include_router(reptiles_router.router)
app.include_router(feeders_router.router)
app.include_router(feedings_router.router)
app.include_router(ha_router.router)
app.include_router(importer_router.router)
app.include_router(push_router.router)
app.include_router(schedules_router.router)
app.include_router(system_router.router)
app.include_router(updates_router.router)
app.include_router(alerts_router.router)


# Legacy pre-rebrand URLs: /feeders/* → /consumables/* and /bulk/* →
# /quick-actions/*. Kept so old bookmarks and links keep working; 302 (not
# 301) so a cached redirect never outlives a future rename, query string
# preserved. GET only — old form posts aren't bookmarkable.
@app.get("/feeders", include_in_schema=False)
@app.get("/feeders/{rest:path}", include_in_schema=False)
@app.get("/bulk", include_in_schema=False)
@app.get("/bulk/{rest:path}", include_in_schema=False)
def legacy_rebrand_redirect(request: Request, rest: str = "") -> RedirectResponse:
    path = request.url.path
    if path.startswith("/feeders"):
        target = "/consumables" + path[len("/feeders"):]
    else:
        target = "/quick-actions" + path[len("/bulk"):]
    if request.url.query:
        target = f"{target}?{request.url.query}"
    return RedirectResponse(target, status_code=302)


@app.get("/sw.js", include_in_schema=False)
def service_worker() -> Response:
    """Serve the service worker at the site root.

    A worker registered from /static/sw.js would be scoped to /static/ only;
    serving it from / (with Service-Worker-Allowed) lets it control the whole
    app. Read from disk on each request so container rebuilds never ship a
    stale worker. The ``__APP_VERSION__`` and ``__ASSET_V__`` placeholders in
    the cache name are substituted here: the asset stamp (compiled-CSS mtime)
    rotates on every stylesheet rebuild, so each deploy ships a fresh cache
    name and the activate handler evicts the previous one.
    """
    from .jinja import asset_v

    body = (Path("app/static") / "sw.js").read_text(encoding="utf-8").replace(
        "__APP_VERSION__", APP_VERSION
    ).replace("__ASSET_V__", asset_v())
    return Response(
        content=body,
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


def home_redirect() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


KIND_LABELS = {
    "feeding": "Feeding",
    "cleaning": "Cleaning",
    "supplement": "Supplement",
    "weighing": "Weighing",
    "water_change": "Water change",
    "bulb_replacement": "Bulb replacement",
    "custom": "Task",
}

# Labels for the event types shown in the dashboard's activity feed.
EVENT_LABELS = {
    "cleaning": "Cleaning",
    "water_change": "Water change",
    "shed_complete": "Shed complete",
    "vet": "Vet visit",
    "medication": "Medication",
}


def _enclosure_readings(db: Session) -> dict:
    """Latest cached HA reading per enclosure (M6 cache — never calls HA).

    Each value is a list of ``{"kind", "label", "value", "unit", "status"}``
    where ``status`` is ``"warn"`` when the value falls outside the mapping's
    min/max range and ``"ok"`` otherwise.
    """
    rows = db.execute(
        select(HAEntityMapping, HACache.value)
        .outerjoin(HACache, HACache.entity_id == HAEntityMapping.entity_id)
        .where(HAEntityMapping.is_active.is_(True))
        .order_by(HAEntityMapping.entity_id)
    ).all()
    # Stable re-sort: per-enclosure display order is Temperature →
    # Thermostat → Humidity (same key the enclosure tiles use).
    rows.sort(key=lambda row: sensor_sort_key(row[0]))
    readings: dict = {}
    for mapping, value in rows:
        if value is None:
            continue
        status = "ok"
        if (mapping.min_value is not None and value < mapping.min_value) or (
            mapping.max_value is not None and value > mapping.max_value
        ):
            status = "warn"
        readings.setdefault(mapping.enclosure_id, []).append(
            {
                "kind": mapping.kind,
                "label": mapping.display_name
                or mapping.entity_id.split(".", 1)[-1].replace("_", " "),
                "value": value,
                "unit": mapping.unit,
                "status": status,
            }
        )
    return readings


@app.get("/", include_in_schema=False)
def home(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    all_keepers: bool = Depends(get_all_keepers),
):
    if user is None:
        return home_redirect()

    # Per-keeper scoping: every widget below is limited to the resources the
    # user owns or is shared with (admins with "All Keepers" see everything —
    # a ``None`` id set means no restriction).
    reptile_ids = visible_ids(db, user, Reptile, "reptile", all_keepers)
    enclosure_ids = visible_ids(db, user, Enclosure, "enclosure", all_keepers)
    feeder_ids = visible_ids(db, user, FeederItem, "feeder", all_keepers)

    today = local_today()
    # End of the viewer's local "today", expressed as a UTC instant.
    end_of_today = (
        datetime.strptime(today, "%Y-%m-%d")
        .replace(hour=23, minute=59, second=59, tzinfo=local_tz())
        .astimezone(timezone.utc)
    )

    open_alerts_all = [
        a
        for a in db.scalars(
            select(Alert)
            .where(Alert.resolved_at.is_(None))
            .order_by(Alert.created_at.desc())
        )
        if alerts_router._alert_visible(
            db, user, a, {"reptile": reptile_ids, "enclosure": enclosure_ids, "feeder": feeder_ids}
        )
    ]
    # Dashboard shows only the 5 most recent open alerts; the full list
    # lives on /alerts (linked when there are more than 5).
    open_alerts = open_alerts_all[:5]
    reptile_count_query = (
        select(func.count()).select_from(Reptile).where(Reptile.status == "active")
    )
    if reptile_ids is not None:
        reptile_count_query = reptile_count_query.where(Reptile.id.in_(reptile_ids or [-1]))
    reptile_count = db.scalar(reptile_count_query)

    # Which open alerts resolve via restock: low-stock alerts whose size still
    # exists and the user can edit (same rule as the alerts page) — their
    # "Resolve" button links to the restock screen.
    can_restock: dict[int, bool] = {}
    for a in open_alerts:
        if a.kind != "low_stock" or a.reference_type != "feeder_size":
            continue
        size = alerts_router._get_size_or_none(db, a.reference_id)
        can_restock[a.id] = size is not None and can_edit(db, user, size.item)

    # Tasks due today or overdue: active schedules whose due date falls on or
    # before the viewer's local today. Overdue means the due date's local
    # calendar day has fully passed — same rule as the scheduler's alert check.
    due_schedule_query = (
        select(Schedule)
        .where(
            Schedule.is_active.is_(True),
            # Boundary uses the same ".000Z" text format as stored timestamps.
            Schedule.next_due_at
            <= end_of_today.strftime("%Y-%m-%dT%H:%M:%S") + ".000Z",
        )
        .order_by(Schedule.next_due_at)
    )
    # A schedule is shown when its linked reptile/enclosure is visible, or
    # when the schedule itself is explicitly shared with the user (None =
    # admins with "All Keepers", no restriction).
    schedule_ids = schedule_visible_ids(db, user, all_keepers)
    if schedule_ids is not None:
        due_schedule_query = due_schedule_query.where(
            Schedule.id.in_(schedule_ids or [-1])
        )
    due_schedules = db.scalars(due_schedule_query).all()
    reptile_names = dict(
        db.execute(select(Reptile.id, Reptile.name).where(Reptile.status == "active")).all()
    )
    enclosure_names = dict(db.execute(select(Enclosure.id, Enclosure.name)).all())
    for s in due_schedules:
        # Template-only flag: due today is NOT overdue — it only becomes
        # overdue once local today is strictly after the due date (same
        # guarded comparison as the scheduler's alert check).
        due_local = utc_to_local_date(s.next_due_at)
        s.overdue = bool(due_local) and due_local < today
        s.target_label = (
            reptile_names.get(s.target_id)
            if s.target_type == "reptile"
            else enclosure_names.get(s.target_id)
        ) or "Unknown target"
    quick_log_prefills = schedules_router._quick_log_prefills(
        db, list(due_schedules), user, all_keepers
    )

    enclosure_query = select(Enclosure).order_by(Enclosure.name)
    if enclosure_ids is not None:
        enclosure_query = enclosure_query.where(Enclosure.id.in_(enclosure_ids or [-1]))
    enclosure_readings = _enclosure_readings(db)
    enclosure_cards = []
    for enc in db.scalars(enclosure_query).all():
        reptile_query = (
            select(Reptile)
            .where(Reptile.enclosure_id == enc.id, Reptile.status == "active")
            .order_by(Reptile.name)
        )
        if reptile_ids is not None:
            reptile_query = reptile_query.where(Reptile.id.in_(reptile_ids or [-1]))
        reptiles = db.scalars(reptile_query).all()
        enclosure_cards.append(
            {
                "id": enc.id,
                "name": enc.name,
                "location": enc.location,
                "reptiles": reptiles,
                "readings": enclosure_readings.get(enc.id, []),
            }
        )

    low_stock_query = (
        select(FeederItem.name, FeederSize.name, FeederStock.quantity, FeederStock.low_stock_at)
        .join(FeederSize, FeederSize.feeder_item_id == FeederItem.id)
        .join(FeederStock, FeederStock.feeder_size_id == FeederSize.id)
        .where(
            # Strictly below the threshold, and only when one is set
            # (low_stock_at = 0 disables alerting for the size). Buy-as-needed
            # sizes (restock off) never show here, matching the alert engine.
            FeederStock.quantity < FeederStock.low_stock_at,
            FeederStock.low_stock_at > 0,
            FeederItem.is_archived.is_(False),
            FeederItem.track_inventory.is_(True),
            FeederSize.restock.is_(True),
            FeederSize.is_archived.is_(False),
        )
        .order_by(FeederItem.name, FeederSize.name)
    )
    if feeder_ids is not None:
        low_stock_query = low_stock_query.where(FeederItem.id.in_(feeder_ids or [-1]))
    low_stock = db.execute(low_stock_query).all()

    # Recent activity: feedings, care events and manual bulb changes from the
    # last 7 days, merged into ONE list sorted by effective date. Each source
    # is fetched separately (different shapes/scopes), then sorted together —
    # previously the template rendered feedings and events as two lists, so a
    # 5-day-old event appeared above a newer feeding. Bulk-page events store
    # date-only ``occurred_at`` (local midnight via ``_parse_stored``);
    # feedings and bulb changes store full UTC instants.
    activity_cutoff = (end_of_today - timedelta(days=7)).strftime("%Y-%m-%d")

    feeding_query = (
        select(Feeding)
        .where(Feeding.fed_at >= activity_cutoff)
        .order_by(Feeding.fed_at.desc())
        .limit(12)
    )
    if reptile_ids is not None:
        feeding_query = feeding_query.where(Feeding.reptile_id.in_(reptile_ids or [-1]))
    feedings = db.scalars(feeding_query).all()
    for f in feedings:
        f.reptile_name = reptile_names.get(f.reptile_id, "Unknown reptile")

    event_types = ["cleaning", "water_change", "shed_complete", "vet", "medication"]
    event_query = (
        select(Event)
        .where(Event.event_type.in_(event_types))
        .where(Event.occurred_at >= activity_cutoff)
        .order_by(Event.occurred_at.desc())
        .limit(12)
    )
    if reptile_ids is not None:
        event_query = event_query.where(Event.reptile_id.in_(reptile_ids or [-1]))
    events = db.scalars(event_query).all()
    for e in events:
        e.reptile_name = reptile_names.get(e.reptile_id, "Unknown reptile")

    bulb_query = (
        select(BulbChange)
        .where(BulbChange.occurred_at >= activity_cutoff)
        .order_by(BulbChange.occurred_at.desc())
        .limit(12)
    )
    if enclosure_ids is not None:
        bulb_query = bulb_query.where(BulbChange.enclosure_id.in_(enclosure_ids or [-1]))
    bulb_changes = db.scalars(bulb_query).all()
    enclosure_names = {
        enc.id: enc.name
        for enc in db.scalars(select(Enclosure).where(Enclosure.id.in_([bc.enclosure_id for bc in bulb_changes] or [-1])))
    }
    size_labels: dict[int, str] = {}
    for bc in bulb_changes:
        if bc.bulb_size_id and bc.bulb_size_id not in size_labels:
            size = db.get(FeederSize, bc.bulb_size_id)
            size_labels[bc.bulb_size_id] = f"{size.item.name} — {size.name}" if size and size.item else ""

    def _activity_key(row, attr: str) -> datetime:
        # Feedings store ``fed_at``; events and bulb changes store ``occurred_at``.
        return _parse_stored(getattr(row, attr)) or datetime.min.replace(tzinfo=timezone.utc)

    recent_activity = sorted(
        [{"kind": "feeding", "row": f, "at": _activity_key(f, "fed_at")} for f in feedings]
        + [{"kind": "event", "row": e, "at": _activity_key(e, "occurred_at")} for e in events]
        + [{"kind": "bulb", "row": bc, "at": _activity_key(bc, "occurred_at")} for bc in bulb_changes],
        key=lambda entry: entry["at"],
        reverse=True,
    )[:12]

    response = templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "user": user,
            "settings": settings,
            "flash": get_flash(request),
            "open_alerts": open_alerts,
            "open_alerts_total": len(open_alerts_all),
            "can_restock": can_restock,
            "reptile_count": reptile_count or 0,
            "kind_labels": KIND_LABELS,
            "event_labels": EVENT_LABELS,
            "due_schedules": due_schedules,
            "quick_log_prefills": quick_log_prefills,
            "quick_log_statuses": schedules_router.QUICK_LOG_STATUSES,
            "size_options": schedules_router._size_options(db, user, all_keepers, exclude_category="Bulb"),
            "enclosure_cards": enclosure_cards,
            "low_stock": low_stock,
            "recent_activity": recent_activity,
            "enclosure_names": enclosure_names,
            "size_labels": size_labels,
            "today": format_local_date(today),
        },
    )
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


@app.get("/toggle-all-keepers", include_in_schema=False)
def toggle_all_keepers(
    request: Request,
    next_url: str = Query("/", alias="next"),
    user: User | None = Depends(get_current_user),
):
    """Flip the admin "All Keepers" cookie and return to the originating page.

    The flag lives in a cookie (not the URL) so it survives filter clicks
    and navigation between pages. Only admins may set it, and the scoping
    helpers re-check the role before honouring it.
    """
    if user is None:
        return home_redirect()
    if user.role != "admin":
        return RedirectResponse("/", status_code=303)
    # Only redirect within the app — never to an absolute or
    # protocol-relative URL (open-redirect guard).
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = "/"
    response = RedirectResponse(next_url, status_code=303)
    if request.cookies.get(ALL_KEEPERS_COOKIE) == "1":
        response.delete_cookie(ALL_KEEPERS_COOKIE)
    else:
        response.set_cookie(
            ALL_KEEPERS_COOKIE,
            "1",
            max_age=SESSION_MAX_AGE,
            httponly=True,
            samesite="lax",
        )
    return response


THEME_CYCLE = {"light": "dark", "dark": "system", "system": "light"}


@app.get("/theme", include_in_schema=False)
def cycle_theme(
    request: Request,
    next_url: str = Query("/", alias="next"),
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    """Cycle the signed-in user's theme: light → dark → system → light.

    The preference lives on the user row so it follows the account across
    devices; the header button links here and bounces back to the page the
    user was on. Anonymous visitors always get the OS-driven default and
    are sent to the login page.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    user.theme = THEME_CYCLE.get(user.theme or "system", "dark")
    db.commit()
    # Only redirect within the app — never to an absolute or
    # protocol-relative URL (open-redirect guard, same as toggle-all-keepers).
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = "/"
    return RedirectResponse(next_url, status_code=303)


@app.get("/healthz")
def healthz():
    return JSONResponse({"status": "ok", "app": settings.app_name})


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)

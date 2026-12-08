"""Reptile Keeper — FastAPI application entry point."""
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .auth import (
    FLASH_COOKIE,
    Redirect,
    bootstrap_admin_session,
    get_current_user,
    get_flash,
)
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import get_settings
from .database import SessionLocal, engine, get_db
from .models import (
    Alert,
    Base,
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
    utcnow,
)
from .scoping import can_edit, visible_ids
from .timeutil import local_today, local_tz
from . import scheduler
from .routers import alerts as alerts_router
from .routers import auth as auth_router
from .routers import backup as backup_router
from .routers import bulk as bulk_router
from .routers import care_logs as care_logs_router
from .routers import enclosures as enclosures_router
from .routers import feeders as feeders_router
from .routers import feedings as feedings_router
from .routers import ha as ha_router
from .routers import importer as importer_router
from .routers import reptiles as reptiles_router
from .routers import schedules as schedules_router

settings = get_settings()
# Surface app-level logs (e.g. the scheduler's check summaries) in container
# stdout — uvicorn only configures its own loggers.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
Base.metadata.create_all(engine)  # safety net; alembic upgrade head runs at boot

templates = Jinja2Templates(directory="app/templates")


def _parse_stored(value: str | None) -> datetime | None:
    """Parse a stored UTC ISO string (``YYYY-MM-DDTHH:MM:SS.fffZ`` or
    date-only ``YYYY-MM-DD``) into a timezone-aware UTC datetime."""
    if not value:
        return None
    text = value.strip()
    if len(text) == 10:
        try:
            return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def fmt_date(value: str | None) -> str:
    """A stored UTC date or timestamp rendered in the viewer's local timezone
    as ``MM/dd/yyyy``. Empty string when missing or unparseable."""
    dt = _parse_stored(value)
    if dt is None:
        return ""
    return dt.astimezone(local_tz()).strftime("%m/%d/%Y")


def fmt_datetime(value: str | None) -> str:
    """A stored UTC date or timestamp rendered in the viewer's local timezone
    as ``MM/dd/yyyy hh:mm AM/PM``. Empty string when missing or unparseable."""
    dt = _parse_stored(value)
    if dt is None:
        return ""
    local = dt.astimezone(local_tz())
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{local:%m/%d/%Y} {hour}:{local:%M} {local:%p}"


templates.env.filters["fmt_date"] = fmt_date
templates.env.filters["fmt_datetime"] = fmt_datetime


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
    """Bounce raised by require_* dependencies (303 See Other)."""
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
app.include_router(auth_router.router)
app.include_router(backup_router.router)
app.include_router(bulk_router.router)
app.include_router(care_logs_router.router)
app.include_router(enclosures_router.router)
app.include_router(reptiles_router.router)
app.include_router(feeders_router.router)
app.include_router(feedings_router.router)
app.include_router(ha_router.router)
app.include_router(importer_router.router)
app.include_router(schedules_router.router)
app.include_router(alerts_router.router)


def home_redirect() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


KIND_LABELS = {
    "feeding": "Feeding",
    "cleaning": "Cleaning",
    "supplement": "Supplement",
    "weighing": "Weighing",
    "water_change": "Water change",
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
    all_keepers: bool = False,
):
    if user is None:
        return home_redirect()

    # Per-keeper scoping: every widget below is limited to the resources the
    # user owns or is shared with (admins with "All Keepers" see everything —
    # a ``None`` id set means no restriction).
    reptile_ids = visible_ids(db, user, Reptile, "reptile", all_keepers)
    enclosure_ids = visible_ids(db, user, Enclosure, "enclosure", all_keepers)
    feeder_ids = visible_ids(db, user, FeederItem, "feeder", all_keepers)

    now = utcnow()
    today = local_today()
    # End of the viewer's local "today", expressed as a UTC instant.
    end_of_today = (
        datetime.strptime(today, "%Y-%m-%d")
        .replace(hour=23, minute=59, second=59, tzinfo=local_tz())
        .astimezone(timezone.utc)
    )

    open_alerts = [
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
    reptile_count_query = (
        select(func.count()).select_from(Reptile).where(Reptile.status == "active")
    )
    if reptile_ids is not None:
        reptile_count_query = reptile_count_query.where(Reptile.id.in_(reptile_ids or [-1]))
    reptile_count = db.scalar(reptile_count_query)

    # Schedule-backed alerts only: snooze advances the due date, so it is only
    # offered while the schedule is still active (same rule as the alerts
    # page — paused schedules just resolve).
    alert_schedules: dict = {}
    schedule_alert_ids = {
        a.reference_id for a in open_alerts if a.reference_type == "schedule"
    }
    if schedule_alert_ids:
        for s in db.scalars(
            select(Schedule).where(
                Schedule.id.in_(schedule_alert_ids), Schedule.is_active.is_(True)
            )
        ):
            alert_schedules[s.id] = s

    # Which open alerts resolve via restock: low-stock alerts whose size still
    # exists and the user can edit (same rule as the alerts page) — their
    # "Resolve" button links to the restock screen.
    can_restock: dict[int, bool] = {}
    for a in open_alerts:
        if a.kind != "low_stock" or a.reference_type != "feeder_size":
            continue
        size = alerts_router._get_size_or_none(db, a.reference_id)
        can_restock[a.id] = size is not None and can_edit(db, user, size.item)

    # Tasks due today or overdue: active schedules due on/before end of local
    # today (same text-comparison semantics as the scheduler's overdue check).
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
    if reptile_ids is not None or enclosure_ids is not None:
        # A schedule is shown when its target reptile or enclosure is.
        clauses = []
        if reptile_ids is not None:
            clauses.append(
                (Schedule.target_type == "reptile")
                & Schedule.target_id.in_(reptile_ids or [-1])
            )
        if enclosure_ids is not None:
            clauses.append(
                (Schedule.target_type == "enclosure")
                & Schedule.target_id.in_(enclosure_ids or [-1])
            )
        due_schedule_query = due_schedule_query.where(or_(*clauses))
    due_schedules = db.scalars(due_schedule_query).all()
    reptile_names = dict(
        db.execute(select(Reptile.id, Reptile.name).where(Reptile.status == "active")).all()
    )
    enclosure_names = dict(db.execute(select(Enclosure.id, Enclosure.name)).all())
    for s in due_schedules:
        s.overdue = s.next_due_at <= now  # template-only flag
        s.target_label = (
            reptile_names.get(s.target_id)
            if s.target_type == "reptile"
            else enclosure_names.get(s.target_id)
        ) or "Unknown target"
    quick_log_prefills = schedules_router._quick_log_prefills(db, list(due_schedules))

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
        .where(FeederStock.quantity <= FeederStock.low_stock_at)
        .order_by(FeederItem.name, FeederSize.name)
    )
    if feeder_ids is not None:
        low_stock_query = low_stock_query.where(FeederItem.id.in_(feeder_ids or [-1]))
    low_stock = db.execute(low_stock_query).all()

    feeding_query = (
        select(Feeding)
        .where(Feeding.fed_at >= (end_of_today - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S"))
        .order_by(Feeding.fed_at.desc())
        .limit(8)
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
        .order_by(Event.occurred_at.desc())
        .limit(8)
    )
    if reptile_ids is not None:
        event_query = event_query.where(Event.reptile_id.in_(reptile_ids or [-1]))
    events = db.scalars(event_query).all()
    for e in events:
        e.reptile_name = reptile_names.get(e.reptile_id, "Unknown reptile")

    response = templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "user": user,
            "settings": settings,
            "flash": get_flash(request),
            "open_alerts": open_alerts,
            "alert_schedules": alert_schedules,
            "can_restock": can_restock,
            "reptile_count": reptile_count or 0,
            "kind_labels": KIND_LABELS,
            "event_labels": EVENT_LABELS,
            "due_schedules": due_schedules,
            "quick_log_prefills": quick_log_prefills,
            "quick_log_statuses": schedules_router.QUICK_LOG_STATUSES,
            "size_options": schedules_router._size_options(db),
            "enclosure_cards": enclosure_cards,
            "low_stock": low_stock,
            "feedings": feedings,
            "events": events,
            "today": today,
            "can_all_keepers": user.role == "admin",
            "all_keepers": all_keepers,
        },
    )
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


@app.get("/healthz")
def healthz():
    return JSONResponse({"status": "ok", "app": settings.app_name})


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)

"""Reptile Keeper — FastAPI application entry point."""
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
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
from .routers import reptiles as reptiles_router
from .routers import schedules as schedules_router

settings = get_settings()
# Surface app-level logs (e.g. the scheduler's check summaries) in container
# stdout — uvicorn only configures its own loggers.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
Base.metadata.create_all(engine)  # safety net; alembic upgrade head runs at boot

templates = Jinja2Templates(directory="app/templates")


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
):
    if user is None:
        return home_redirect()

    now = utcnow()
    today = local_today()
    # End of the viewer's local "today", expressed as a UTC instant.
    end_of_today = (
        datetime.strptime(today, "%Y-%m-%d")
        .replace(hour=23, minute=59, second=59, tzinfo=local_tz())
        .astimezone(timezone.utc)
    )

    open_alerts = db.scalars(
        select(Alert).where(Alert.resolved_at.is_(None)).order_by(Alert.created_at.desc())
    ).all()
    reptile_count = db.scalar(
        select(func.count()).select_from(Reptile).where(Reptile.status == "active")
    )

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

    # Tasks due today or overdue: active schedules due on/before end of local
    # today (same text-comparison semantics as the scheduler's overdue check).
    due_schedules = db.scalars(
        select(Schedule)
        .where(
            Schedule.is_active.is_(True),
            # Boundary uses the same ".000Z" text format as stored timestamps.
            Schedule.next_due_at
            <= end_of_today.strftime("%Y-%m-%dT%H:%M:%S") + ".000Z",
        )
        .order_by(Schedule.next_due_at)
    ).all()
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

    enclosure_cards = []
    for enc in db.scalars(select(Enclosure).order_by(Enclosure.name)).all():
        reptiles = db.scalars(
            select(Reptile)
            .where(Reptile.enclosure_id == enc.id, Reptile.status == "active")
            .order_by(Reptile.name)
        ).all()
        enclosure_cards.append(
            {
                "id": enc.id,
                "name": enc.name,
                "location": enc.location,
                "reptiles": reptiles,
                "readings": _enclosure_readings(db).get(enc.id, []),
            }
        )

    low_stock = db.execute(
        select(FeederItem.name, FeederSize.name, FeederStock.quantity, FeederStock.low_stock_at)
        .join(FeederSize, FeederSize.feeder_item_id == FeederItem.id)
        .join(FeederStock, FeederStock.feeder_size_id == FeederSize.id)
        .where(FeederStock.quantity <= FeederStock.low_stock_at)
        .order_by(FeederItem.name, FeederSize.name)
    ).all()

    feedings = db.scalars(
        select(Feeding)
        .where(Feeding.fed_at >= (end_of_today - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S"))
        .order_by(Feeding.fed_at.desc())
        .limit(8)
    ).all()
    for f in feedings:
        f.reptile_name = reptile_names.get(f.reptile_id, "Unknown reptile")

    event_types = ["cleaning", "water_change", "shed_complete", "vet", "medication"]
    events = db.scalars(
        select(Event)
        .where(Event.event_type.in_(event_types))
        .order_by(Event.occurred_at.desc())
        .limit(8)
    ).all()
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
            "reptile_count": reptile_count or 0,
            "kind_labels": KIND_LABELS,
            "event_labels": EVENT_LABELS,
            "due_schedules": due_schedules,
            "enclosure_cards": enclosure_cards,
            "low_stock": low_stock,
            "feedings": feedings,
            "events": events,
            "today": today,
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

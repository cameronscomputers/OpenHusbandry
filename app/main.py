"""Reptile Keeper — FastAPI application entry point."""
import logging
from contextlib import asynccontextmanager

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

from .config import get_settings
from .database import SessionLocal, engine, get_db
from .models import Alert, Base, HASettings, Reptile, User
from . import scheduler
from .routers import alerts as alerts_router
from .routers import auth as auth_router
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


app.add_exception_handler(Redirect, _redirect_handler)

app.mount("/static", StaticFiles(directory="app/static"), name="static")
app.mount("/photos", StaticFiles(directory=settings.photos_dir), name="photos")
app.include_router(auth_router.router)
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


@app.get("/", include_in_schema=False)
def home(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if user is None:
        return home_redirect()
    open_alerts = db.scalars(
        select(Alert).where(Alert.resolved_at.is_(None)).order_by(Alert.created_at.desc())
    ).all()
    reptile_count = db.scalar(
        select(func.count()).select_from(Reptile).where(Reptile.status == "active")
    )
    flash = get_flash(request)
    response = templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "user": user,
            "settings": settings,
            "flash": flash,
            "open_alerts": open_alerts,
            "reptile_count": reptile_count or 0,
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

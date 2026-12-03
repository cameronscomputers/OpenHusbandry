"""Enclosure CRUD: list, create, edit, delete, and per-enclosure detail view."""
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..auth import FLASH_COOKIE, flash_redirect, get_current_user, get_flash
from ..config import get_settings
from ..database import get_db
from ..models import HACache, HAHistory, Enclosure, User
from ..timeutil import local_today, local_tz

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")


def _login_redirect() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


def _render(request: Request, template: str, context: dict):
    """Render a page and clear the one-shot flash cookie (same pattern as /profile)."""
    flash = get_flash(request)
    response = templates.TemplateResponse(request, template, {**context, "flash": flash})
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


def _tile_label(entity_id: str, display_name: str | None = None) -> str:
    """Label for a mapped sensor: the user's display name, falling back to a
    human label from the entity id (``sensor.leviathan_temp`` → ``Leviathan temp``)."""
    if display_name:
        return display_name
    name = entity_id.split(".", 1)[1].replace("_", " ")
    return name[:1].upper() + name[1:]


def _local_timestamp(ts: str | None) -> str | None:
    """Render a canonical UTC timestamp (``…Z``) in the viewer's local timezone."""
    if not ts:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            dt = datetime.strptime(ts, fmt)
            break
        except ValueError:
            continue
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(local_tz()).strftime("%b %-d, %-I:%M %p")


def _ha_tiles(db: Session, enclosures: list[Enclosure]) -> dict[int, list[dict]]:
    """Live temp/humidity tiles per enclosure, read from the SQLite cache only.

    Never calls HA: values come from ``ha_cache`` (the poller's output). Returns
    ``{enclosure_id: [tile, ...]}`` for each enclosure's active temperature and
    humidity mappings; enclosures with none are omitted.
    """
    mappings = [
        m
        for enclosure in enclosures
        for m in enclosure.ha_mappings
        if m.is_active and m.kind in ("temperature", "humidity")
    ]
    if not mappings:
        return {}
    cached = {
        row.entity_id: row
        for row in db.scalars(
            select(HACache).where(HACache.entity_id.in_([m.entity_id for m in mappings]))
        ).all()
    }
    tiles: dict[int, list[dict]] = {}
    for m in mappings:
        row = cached.get(m.entity_id)
        value = row.value if row else None
        unit = m.unit or (row.unit if row else None)
        if value is None:
            status, display = "na", None
        elif (m.min_value is None and m.max_value is None) or (
            (m.min_value is None or value >= m.min_value)
            and (m.max_value is None or value <= m.max_value)
        ):
            status, display = "ok", f"{value:g} {unit}".strip()
        else:
            status, display = "warning", f"{value:g} {unit}".strip()
        tiles.setdefault(m.enclosure_id, []).append(
            {
                "entity_id": m.entity_id,
                "label": _tile_label(m.entity_id, m.display_name),
                "kind": m.kind,
                "value": display,
                "status": status,
                "updated_at": _local_timestamp(row.updated_at if row else None),
            }
        )
    return tiles


# Sparkline downsampling: average readings into 10-minute buckets so a busy
# sensor (tens of thousands of states over 14 days) stays a few hundred points
# and the detail page stays light (~100 KB of JSON, not megabytes).
SPARKLINE_BUCKET_SECONDS = 600


def _ha_sparklines(db: Session, enclosure: Enclosure) -> dict[str, list[dict]]:
    """14-day cached history points per entity for the detail page's charts.

    Read from ``ha_history`` (the background job's output) only — page loads
    never call HA. Points are averaged into 10-minute buckets (see
    ``SPARKLINE_BUCKET_SECONDS``). Empty mappings get an empty list.
    """
    points: dict[str, list[dict]] = {}
    for m in enclosure.ha_mappings:
        if not (m.is_active and m.kind in ("temperature", "humidity")):
            continue
        rows = db.scalars(
            select(HAHistory)
            .where(HAHistory.entity_id == m.entity_id)
            .order_by(HAHistory.started_at)
        ).all()
        buckets: dict[int, list[float]] = {}
        for r in rows:
            epoch = int(datetime.fromisoformat(r.started_at.replace("Z", "+00:00")).timestamp())
            buckets.setdefault(epoch // SPARKLINE_BUCKET_SECONDS, []).append(r.value)
        pts = [
            {
                "t": datetime.fromtimestamp(
                    bucket * SPARKLINE_BUCKET_SECONDS, tz=timezone.utc
                ).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                "v": sum(vals) / len(vals),
            }
            for bucket, vals in sorted(buckets.items())
        ]
        # Carry the latest value forward to "now" so the line reaches the right
        # edge of the chart window instead of stopping at the last reading.
        if pts:
            pts.append(
                {
                    "t": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
                    + "Z",
                    "v": pts[-1]["v"],
                }
            )
        points[m.entity_id] = pts
    return points


@router.get("/enclosures")
def enclosure_list(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if user is None:
        return _login_redirect()
    enclosures = db.scalars(select(Enclosure).order_by(Enclosure.name)).all()
    return _render(
        request,
        "enclosures.html",
        {
            "user": user,
            "settings": get_settings(),
            "enclosures": enclosures,
            "tiles": _ha_tiles(db, enclosures),
        },
    )


@router.get("/enclosures/new")
def enclosure_new(
    request: Request,
    user: User | None = Depends(get_current_user),
):
    if user is None:
        return _login_redirect()
    return _render(
        request,
        "enclosure_form.html",
        {"user": user, "settings": get_settings(), "enclosure": None, "error": None},
    )


@router.post("/enclosures")
def enclosure_create(
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    name: str = Form(""),
    location: str = Form(""),
    notes: str = Form(""),
):
    if user is None:
        return _login_redirect()
    name = name.strip()
    if not name:
        return flash_redirect("/enclosures/new", "Enclosure name is required.")
    enclosure = Enclosure(
        name=name, location=location.strip() or None, notes=notes.strip() or None
    )
    db.add(enclosure)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect("/enclosures", "An enclosure with that name already exists.")
    return flash_redirect(f"/enclosures/{enclosure.id}", f"Created enclosure {enclosure.name}.")


@router.get("/enclosures/{enclosure_id}")
def enclosure_detail(
    request: Request,
    enclosure_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if user is None:
        return _login_redirect()
    enclosure = db.get(Enclosure, enclosure_id)
    if enclosure is None:
        return flash_redirect("/enclosures", "Enclosure not found.")
    reptiles = enclosure.reptiles
    reptiles.sort(key=lambda r: (r.status != "active", r.name.lower()))
    tiles = _ha_tiles(db, [enclosure])
    return _render(
        request,
        "enclosure_detail.html",
        {
            "user": user,
            "settings": get_settings(),
            "enclosure": enclosure,
            "reptiles": reptiles,
            "today": local_today(),
            "tiles": tiles,
            "unit_for": {t["entity_id"]: t["value"] for t in tiles.get(enclosure.id, [])},
            "sparklines": _ha_sparklines(db, enclosure),
        },
    )


@router.get("/enclosures/{enclosure_id}/edit")
def enclosure_edit(
    request: Request,
    enclosure_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if user is None:
        return _login_redirect()
    enclosure = db.get(Enclosure, enclosure_id)
    if enclosure is None:
        return flash_redirect("/enclosures", "Enclosure not found.")
    return _render(
        request,
        "enclosure_form.html",
        {"user": user, "settings": get_settings(), "enclosure": enclosure, "error": None},
    )


@router.post("/enclosures/{enclosure_id}")
def enclosure_update(
    enclosure_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    name: str = Form(""),
    location: str = Form(""),
    notes: str = Form(""),
):
    if user is None:
        return _login_redirect()
    enclosure = db.get(Enclosure, enclosure_id)
    if enclosure is None:
        return flash_redirect("/enclosures", "Enclosure not found.")
    name = name.strip()
    if not name:
        return flash_redirect(
            f"/enclosures/{enclosure_id}/edit", "Enclosure name is required."
        )
    enclosure.name = name
    enclosure.location = location.strip() or None
    enclosure.notes = notes.strip() or None
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect(
            f"/enclosures/{enclosure_id}/edit", "An enclosure with that name already exists."
        )
    return flash_redirect(f"/enclosures/{enclosure_id}", f"Updated enclosure {name}.")


@router.post("/enclosures/{enclosure_id}/delete")
def enclosure_delete(
    enclosure_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if user is None:
        return _login_redirect()
    enclosure = db.get(Enclosure, enclosure_id)
    if enclosure is None:
        return flash_redirect("/enclosures", "Enclosure not found.")
    name = enclosure.name
    housed = len(enclosure.reptiles)
    db.delete(enclosure)
    db.commit()
    message = f"Deleted enclosure {name}."
    if housed:
        message += f" Its {housed} reptile{'s' if housed != 1 else ''} are now unhoused."
    return flash_redirect("/enclosures", message)

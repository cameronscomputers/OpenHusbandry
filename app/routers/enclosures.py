"""Enclosure CRUD: list, create, edit, delete, and per-enclosure detail view."""
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..auth import (
    FLASH_COOKIE,
    VIEWER_READONLY,
    flash_redirect,
    get_all_keepers,
    get_current_user,
    get_flash,
    require_writer,
)
from ..config import get_settings
from ..database import get_db
from ..models import (
    HACache,
    HAHistory,
    Enclosure,
    ResourceShare,
    Reptile,
    User,
    UserNotificationPref,
)
from ..scoping import can_edit, can_manage, can_view, owner_display_name, scoped_filter, share_targets
from ..timeutil import local_today, local_tz

from ..jinja import templates  # shared env — see app/jinja.py
from .schedules import purge_schedules_for

router = APIRouter()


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
    return dt.astimezone(local_tz()).strftime("%m/%d/%Y %-I:%M %p")


def _notify_enabled(db: Session, user: User, resource_type: str, resource_id: int) -> bool:
    """Effective per-resource notify state for this user.

    No row (or a row with enabled=1) means enabled; only an explicit
    enabled=0 row suppresses alerts.
    """
    pref = db.scalar(
        select(UserNotificationPref).where(
            UserNotificationPref.user_id == user.id,
            UserNotificationPref.resource_type == resource_type,
            UserNotificationPref.resource_id == resource_id,
        )
    )
    return pref is None or pref.enabled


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

    No point is invented between readings: while an entity is
    unknown/unavailable the writer logs nothing, so the chart's x-axis (a
    linear time scale) simply runs on with a visible gap.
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
        points[m.entity_id] = pts
    return points


def _share_context(db: Session, user: User, enclosure: Enclosure) -> dict:
    """Context for the share controls on detail/edit pages.

    Owners, admins and ``edit``-shared users may manage shares; everyone
    who can view the enclosure sees the current share list.
    """
    can = can_edit(db, user, enclosure)
    shares = (
        db.scalars(
            select(ResourceShare).where(
                ResourceShare.resource_type == "enclosure",
                ResourceShare.resource_id == enclosure.id,
            )
        ).all()
        if can_view(db, user, enclosure)
        else []
    )
    manage = can and can_manage(user)
    return {
        "shares": shares,
        "other_users": (
            share_targets(db, user, db.get(User, enclosure.owner_id), shares)
            if manage
            else []
        ),
        "can_manage_shares": manage,
        "owner_name": owner_display_name(db, user, enclosure),
    }


@router.get("/enclosures")
def enclosure_list(
    request: Request,
    location: str = "",
    all_keepers: bool = Depends(get_all_keepers),
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if user is None:
        return _login_redirect()
    q = select(Enclosure)
    scope = scoped_filter(Enclosure, user, db, "enclosure", all_keepers)
    if scope is not None:
        q = q.where(scope)
    visible = db.scalars(q.order_by(Enclosure.name)).all()
    locations = sorted(
        {e.location for e in visible if e.location},
    )
    if location:
        visible = [e for e in visible if e.location == location]
    return _render(
        request,
        "enclosures.html",
        {
            "user": user,
            "settings": get_settings(),
            "enclosures": visible,
            "tiles": _ha_tiles(db, visible),
            "all_locations": locations,
            "location": location,
            "can_all_keepers": user.role == "admin",
            "all_keepers": all_keepers,
        },
    )


@router.get("/enclosures/new")
def enclosure_new(
    request: Request,
    user: User | None = Depends(get_current_user),
):
    if user is None:
        return _login_redirect()
    if user.role == "viewer":
        return flash_redirect("/enclosures", VIEWER_READONLY)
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
    if user.role == "viewer":
        return flash_redirect("/enclosures", VIEWER_READONLY)
    name = name.strip()
    if not name:
        return flash_redirect("/enclosures/new", "Enclosure name is required.")
    enclosure = Enclosure(
        name=name,
        location=location.strip() or None,
        notes=notes.strip() or None,
        owner_id=user.id,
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
    if enclosure is None or not can_view(db, user, enclosure):
        return flash_redirect("/enclosures", "Enclosure not found.")
    reptiles = [r for r in enclosure.reptiles if can_view(db, user, r)]
    reptiles.sort(key=lambda r: (r.status != "active", r.name.lower()))
    tiles = _ha_tiles(db, [enclosure])
    can_transfer_enclosure = user.role == "admin" or enclosure.owner_id == user.id
    transfer_users = (
        db.scalars(
            select(User)
            .where(
                User.role.in_(("keeper", "admin")),
                User.id != user.id,
                User.id != enclosure.owner_id,
            )
            .order_by(User.display_name)
        ).all()
        if can_transfer_enclosure
        else []
    )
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
            "notify_enabled": _notify_enabled(db, user, "enclosure", enclosure.id),
            "can_transfer_enclosure": can_transfer_enclosure,
            "transfer_users": transfer_users,
            "mapped_sensor_count": len(enclosure.ha_mappings),
            **_share_context(db, user, enclosure),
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
    if user.role == "viewer":
        return flash_redirect("/enclosures", VIEWER_READONLY)
    enclosure = db.get(Enclosure, enclosure_id)
    if enclosure is None or not can_view(db, user, enclosure):
        return flash_redirect("/enclosures", "Enclosure not found.")
    return _render(
        request,
        "enclosure_form.html",
        {
            "user": user,
            "settings": get_settings(),
            "enclosure": enclosure,
            "error": None,
            **_share_context(db, user, enclosure),
        },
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
    if user.role == "viewer":
        return flash_redirect("/enclosures", VIEWER_READONLY)
    enclosure = db.get(Enclosure, enclosure_id)
    if enclosure is None or not can_edit(db, user, enclosure):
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
    if user.role == "viewer":
        return flash_redirect("/enclosures", VIEWER_READONLY)
    enclosure = db.get(Enclosure, enclosure_id)
    if enclosure is None or (
        enclosure.owner_id != user.id and user.role != "admin"
    ):
        return flash_redirect("/enclosures", "Enclosure not found.")
    name = enclosure.name
    housed = len(enclosure.reptiles)
    # Polymorphic schedule targets have no FK, so purge them explicitly.
    purge_schedules_for(db, "enclosure", [enclosure_id])
    db.delete(enclosure)
    db.commit()
    message = f"Deleted enclosure {name}."
    if housed:
        message += f" Its {housed} reptile{'s' if housed != 1 else ''} are now unhoused."
    return flash_redirect("/enclosures", message)


@router.post("/enclosures/{enclosure_id}/transfer")
def enclosure_transfer(
    enclosure_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    target_user_id: int = Form(...),
):
    """Transfer ownership to another keeper or admin.

    Gated to owners and admins only. Mapped HA sensors follow the
    enclosure (their access flows through it), and any share rows the new
    owner had on the enclosure or its sensors are removed — ownership
    replaces them.
    """
    enclosure = db.get(Enclosure, enclosure_id)
    if enclosure is None or not (user.role == "admin" or enclosure.owner_id == user.id):
        return flash_redirect("/enclosures", "Enclosure not found.")
    target = db.get(User, target_user_id)
    if target is None or target.role not in ("keeper", "admin"):
        return flash_redirect(f"/enclosures/{enclosure_id}", "Transfer needs a keeper or admin.")
    target_name = target.display_name or target.email
    if target.id == enclosure.owner_id:
        return flash_redirect(
            f"/enclosures/{enclosure_id}", f"{target_name} already owns this enclosure."
        )
    sensor_ids = [m.id for m in enclosure.ha_mappings]
    # Clean up the new owner's now-redundant shares: on the enclosure and
    # on each mapped sensor (sensors are shared via ha_sensor rows).
    for resource_type, resource_ids in (
        ("enclosure", [enclosure.id]),
        ("ha_sensor", sensor_ids),
    ):
        if not resource_ids:
            continue
        db.execute(
            sa_delete(ResourceShare).where(
                ResourceShare.resource_type == resource_type,
                ResourceShare.resource_id.in_(resource_ids),
                ResourceShare.shared_with_user_id == target.id,
            )
        )
    enclosure.owner_id = target.id
    db.commit()
    message = f"Transferred {enclosure.name} to {target_name}."
    if sensor_ids:
        message += (
            f" Its {len(sensor_ids)} mapped sensor"
            f"{'s' if len(sensor_ids) != 1 else ''} transferred with it."
        )
    return flash_redirect(f"/enclosures/{enclosure_id}", message)


@router.post("/enclosures/{enclosure_id}/share")
def enclosure_share(
    enclosure_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    user_id: int = Form(...),
    permission: str = Form("view"),
):
    if user is None:
        return _login_redirect()
    if permission not in ("view", "edit"):
        permission = "view"
    enclosure = db.get(Enclosure, enclosure_id)
    if enclosure is None or not can_view(db, user, enclosure):
        return flash_redirect("/enclosures", "Enclosure not found.")
    if not can_edit(db, user, enclosure) or not can_manage(user):
        return flash_redirect(
            f"/enclosures/{enclosure_id}", "Only the owner or an admin can manage shares."
        )
    target = db.get(User, user_id)
    if target is None:
        return flash_redirect(f"/enclosures/{enclosure_id}", "Unknown user.")
    if target.id == enclosure.owner_id:
        return flash_redirect(
            f"/enclosures/{enclosure_id}", f"{target.display_name} already owns this enclosure."
        )
    existing = db.scalar(
        select(ResourceShare).where(
            ResourceShare.resource_type == "enclosure",
            ResourceShare.resource_id == enclosure.id,
            ResourceShare.shared_with_user_id == user_id,
        )
    )
    if existing:
        existing.permission = permission
        message = f"Updated share: {target.display_name} can now {permission} this enclosure."
    else:
        db.add(
            ResourceShare(
                resource_type="enclosure",
                resource_id=enclosure.id,
                shared_with_user_id=user_id,
                permission=permission,
            )
        )
        message = f"Shared with {target.display_name} ({permission})."
    db.commit()
    return flash_redirect(f"/enclosures/{enclosure_id}", message)


@router.post("/enclosures/{enclosure_id}/unshare")
def enclosure_unshare(
    enclosure_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    user_id: int = Form(...),
):
    if user is None:
        return _login_redirect()
    enclosure = db.get(Enclosure, enclosure_id)
    if enclosure is None or not can_view(db, user, enclosure):
        return flash_redirect("/enclosures", "Enclosure not found.")
    if not can_edit(db, user, enclosure) or not can_manage(user):
        return flash_redirect(
            f"/enclosures/{enclosure_id}", "Only the owner or an admin can manage shares."
        )
    share = db.scalar(
        select(ResourceShare).where(
            ResourceShare.resource_type == "enclosure",
            ResourceShare.resource_id == enclosure.id,
            ResourceShare.shared_with_user_id == user_id,
        )
    )
    if share is not None:
        db.delete(share)
        db.commit()
        message = "Share removed."
    else:
        message = "No share to remove."
    return flash_redirect(f"/enclosures/{enclosure_id}", message)


@router.post("/enclosures/{enclosure_id}/notify")
def enclosure_notify_toggle(
    enclosure_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    enabled: str = Form("1"),
):
    """Toggle this user's alerts for this enclosure.

    Anyone who can view the enclosure may mute their own notifications for
    it (including via a share); a row only ever exists when muted.
    """
    if user is None:
        return _login_redirect()
    enclosure = db.get(Enclosure, enclosure_id)
    if enclosure is None or not can_view(db, user, enclosure):
        return flash_redirect("/enclosures", "Enclosure not found.")
    pref = db.scalar(
        select(UserNotificationPref).where(
            UserNotificationPref.user_id == user.id,
            UserNotificationPref.resource_type == "enclosure",
            UserNotificationPref.resource_id == enclosure_id,
        )
    )
    turning_on = enabled.strip().lower() in ("1", "on", "true", "yes")
    if turning_on:
        # Unmute: a missing row means enabled, so drop the mute row.
        if pref is not None:
            db.delete(pref)
    elif pref is None:
        db.add(
            UserNotificationPref(
                user_id=user.id,
                resource_type="enclosure",
                resource_id=enclosure_id,
                enabled=False,
            )
        )
    else:
        pref.enabled = False
    db.commit()
    state = "on" if turning_on else "off"
    return flash_redirect(
        f"/enclosures/{enclosure_id}", f"Notifications for this enclosure turned {state} for you."
    )

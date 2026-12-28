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
from ..ha import sensor_sort_key
from ..models import (
    HACache,
    HAHistory,
    BulbChange,
    Enclosure,
    EnclosureLamp,
    FeederSize,
    ResourceShare,
    Reptile,
    Schedule,
    User,
    UserNotificationPref,
)
from ..scoping import (
    can_edit,
    can_manage,
    can_view,
    owner_display_name,
    scoped_edit_filter,
    scoped_filter,
    share_targets,
)
from ..services.bulbs import (
    bulb_change_deducted,
    delete_bulb_change,
    edit_bulb_change,
    record_bulb_change,
)
from ..timeutil import is_future_date, local_today, local_tz, utc_to_local_date

from ..jinja import templates  # shared env — see app/jinja.py
from .reptiles import SEXES
from .schedules import _size_options, purge_schedules_for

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
    # Stable sort: per-enclosure tile order is Temperature → Thermostat →
    # Humidity (same key the dashboard readings use), enclosure grouping
    # preserved because Python's sort is stable.
    mappings.sort(key=sensor_sort_key)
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
        },
    )


@router.get("/enclosures/new")
def enclosure_new(
    request: Request,
    all_keepers: bool = Depends(get_all_keepers),
    user: User | None = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if user is None:
        return _login_redirect()
    if user.role == "viewer":
        return flash_redirect("/enclosures", VIEWER_READONLY)
    # Active reptiles the user may edit — candidates for housing in the new
    # enclosure. Includes reptiles already in another enclosure (moving them
    # is allowed); the template shows their current home as a hint.
    candidates: list[Reptile] = []
    enclosure_names: dict[int, str] = {}
    scope = scoped_edit_filter(Reptile, user, db, "reptile", all_keepers)
    stmt = select(Reptile).where(Reptile.status == "active")
    if scope is not None:
        stmt = stmt.where(scope)
    candidates = list(db.scalars(stmt.order_by(Reptile.name)).all())
    housed_ids = {r.enclosure_id for r in candidates if r.enclosure_id is not None}
    if housed_ids:
        enclosure_names = {
            e.id: e.name
            for e in db.scalars(select(Enclosure).where(Enclosure.id.in_(housed_ids))).all()
        }
    return _render(
        request,
        "enclosure_form.html",
        {
            "user": user,
            "settings": get_settings(),
            "enclosure": None,
            "error": None,
            "reptile_candidates": candidates,
            "enclosure_names": enclosure_names,
        },
    )


@router.post("/enclosures")
def enclosure_create(
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    name: str = Form(""),
    location: str = Form(""),
    notes: str = Form(""),
    reptile_name: str = Form(""),
    reptile_species: str = Form(""),
    reptile_sex: str = Form("unknown"),
    existing_reptile_id: str = Form(""),
):
    if user is None:
        return _login_redirect()
    if user.role == "viewer":
        return flash_redirect("/enclosures", VIEWER_READONLY)
    name = name.strip()
    if not name:
        return flash_redirect("/enclosures/new", "Enclosure name is required.")
    # Optional first reptile — either a new one (same minimum as
    # /reptiles/new: name + species) or an existing one moved in here.
    reptile_name = reptile_name.strip()
    reptile_species = reptile_species.strip()
    existing_reptile_id = existing_reptile_id.strip()
    if bool(reptile_name) and existing_reptile_id:
        return flash_redirect(
            "/enclosures/new",
            "Pick either a new reptile or an existing one — not both.",
        )
    if bool(reptile_name) != bool(reptile_species):
        return flash_redirect(
            "/enclosures/new",
            "Reptile name and species are both required (or leave both blank).",
        )
    existing_reptile = None
    if existing_reptile_id:
        try:
            rid = int(existing_reptile_id)
        except ValueError:
            rid = -1
        existing_reptile = db.get(Reptile, rid)
        if existing_reptile is None or not can_edit(db, user, existing_reptile):
            return flash_redirect("/enclosures/new", "Reptile not found.")
        if existing_reptile.status != "active":
            return flash_redirect(
                "/enclosures/new",
                f"{existing_reptile.name} is marked {existing_reptile.status} — "
                "only active reptiles can be housed.",
            )
    if reptile_name:
        # Per-owner unique names — check before creating anything so a clash
        # doesn't leave a half-built enclosure behind.
        if db.scalars(
            select(Reptile).where(Reptile.owner_id == user.id, Reptile.name == reptile_name)
        ).first() is not None:
            return flash_redirect(
                "/enclosures/new",
                f"A reptile named {reptile_name} already exists — pick another "
                "name or leave the reptile fields blank.",
            )
        if reptile_sex not in SEXES:
            reptile_sex = "unknown"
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
    if existing_reptile is not None:
        # Move the existing reptile into the new enclosure. Whatever it was
        # housed in before (if anything) is vacated — schedules and shares
        # on the reptile itself travel with it.
        moved_from = existing_reptile.enclosure_id
        existing_reptile.enclosure_id = enclosure.id
        db.commit()
        if moved_from is not None:
            return flash_redirect(
                f"/enclosures/{enclosure.id}",
                f"Created enclosure {enclosure.name} and moved {existing_reptile.name} "
                "into it from their previous enclosure.",
            )
        return flash_redirect(
            f"/enclosures/{enclosure.id}",
            f"Created enclosure {enclosure.name} and added {existing_reptile.name}.",
        )
    if reptile_name:
        reptile = Reptile(
            name=reptile_name,
            species=reptile_species,
            sex=reptile_sex,
            enclosure_id=enclosure.id,
            owner_id=user.id,
        )
        db.add(reptile)
        try:
            db.commit()
        except IntegrityError:
            # Race against the per-owner name check above — the enclosure
            # still exists, so just report the reptile wasn't added.
            db.rollback()
            return flash_redirect(
                f"/enclosures/{enclosure.id}",
                f"Created enclosure {enclosure.name}, but a reptile named "
                f"{reptile_name} already exists — add it from the reptiles page.",
            )
        return flash_redirect(
            f"/enclosures/{enclosure.id}",
            f"Created enclosure {enclosure.name} and added {reptile_name}.",
        )
    return flash_redirect(f"/enclosures/{enclosure.id}", f"Created enclosure {enclosure.name}.")


@router.get("/enclosures/{enclosure_id}")
def enclosure_detail(
    request: Request,
    enclosure_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    all_keepers: bool = Depends(get_all_keepers),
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
    # Bulb-replacement schedules targeting this enclosure, with the resolved
    # bulb and whether the cycle is due/overdue (viewer-local day). A schedule
    # on a visible enclosure is always visible here (schedule scoping keys off
    # the linked target), so no extra visibility filter is needed.
    today = local_today()
    bulb_rows = []
    for s in db.scalars(
        select(Schedule)
        .where(
            Schedule.target_type == "enclosure",
            Schedule.target_id == enclosure.id,
            Schedule.kind == "bulb_replacement",
        )
        .order_by(Schedule.name)
    ).all():
        size = db.get(FeederSize, s.feeder_size_id) if s.feeder_size_id else None
        bulb_label = None
        if size is not None and size.item is not None and not size.is_archived and not size.item.is_archived:
            bulb_label = f"{size.item.name} — {size.name}"
        # Mirrors the deduct condition in schedules.schedule_done: a tracked,
        # non-archived item with a size attached has live stock to deduct.
        bulb_deductable = (
            size is not None
            and size.item is not None
            and size.item.track_inventory
            and not size.item.is_archived
        )
        due_local = utc_to_local_date(s.next_due_at)
        bulb_rows.append(
            {
                "schedule": s,
                "bulb_label": bulb_label,
                "bulb_deductable": bulb_deductable,
                "due_local": due_local,
                "due": due_local <= today,
                "overdue": due_local < today,
            }
        )
    # Lamp config for this enclosure (name + optional linked bulb size) and
    # the size choices for the log-change form / lamp editor.
    lamps = sorted(enclosure.lamps, key=lambda l: l.name.lower())
    lamp_rows = []
    for lamp in lamps:
        size = db.get(FeederSize, lamp.bulb_size_id) if lamp.bulb_size_id else None
        size_label = None
        if size is not None and size.item is not None and not size.is_archived and not size.item.is_archived:
            size_label = f"{size.item.name} — {size.name}"
        lamp_rows.append({"lamp": lamp, "size_label": size_label})
    can_edit_enclosure = can_edit(db, user, enclosure)
    # Bulb-change forms offer only sizes from the "Bulb" consumable category
    # (case-insensitive — legacy rows may be lowercase); prey sizes belong to
    # the feeding forms instead.
    bulb_size_choices = _size_options(db, user, all_keepers, category="Bulb") if can_edit_enclosure else []
    # Recent manual bulb changes (newest first), with the edit-form prefill:
    # the stored date as a local day, and whether the record actually took
    # bulbs off the ledger (drives the "Adjust Inventory" checkbox state).
    bulb_change_rows = []
    for bc in db.scalars(
        select(BulbChange)
        .where(BulbChange.enclosure_id == enclosure.id)
        .order_by(BulbChange.occurred_at.desc(), BulbChange.id.desc())
        .limit(10)
    ).all():
        size = db.get(FeederSize, bc.bulb_size_id) if bc.bulb_size_id else None
        size_label = None
        if size is not None and size.item is not None:
            size_label = f"{size.item.name} — {size.name}"
        bulb_change_rows.append(
            {
                "change": bc,
                "size_label": size_label,
                "user_name": bc.user.display_name if bc.user is not None else None,
                "date_local": utc_to_local_date(bc.occurred_at),
                "deducted": bulb_change_deducted(db, bc),
            }
        )
    return _render(
        request,
        "enclosure_detail.html",
        {
            "user": user,
            "settings": get_settings(),
            "enclosure": enclosure,
            "reptiles": reptiles,
            "today": today,
            "bulb_rows": bulb_rows,
            "lamp_rows": lamp_rows,
            "bulb_size_choices": bulb_size_choices,
            "can_edit_enclosure": can_edit_enclosure,
            "bulb_change_rows": bulb_change_rows,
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


@router.post("/enclosures/{enclosure_id}/lamps")
def lamp_add(
    enclosure_id: int,
    name: str = Form(""),
    bulb_size_id: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    """Add a lamp to the enclosure's config (name + optional bulb size)."""
    if user is None:
        return _login_redirect()
    if user.role == "viewer":
        return flash_redirect(f"/enclosures/{enclosure_id}", VIEWER_READONLY)
    enclosure = db.get(Enclosure, enclosure_id)
    if enclosure is None or not can_edit(db, user, enclosure):
        return flash_redirect("/enclosures", "Enclosure not found.")
    name = name.strip()
    if not name:
        return flash_redirect(f"/enclosures/{enclosure_id}", "Lamp name is required.")
    size_id = int(bulb_size_id) if bulb_size_id.strip().isdigit() else None
    if size_id is not None:
        size = db.get(FeederSize, size_id)
        if size is None or size.is_archived or size.item is None or size.item.is_archived:
            return flash_redirect(f"/enclosures/{enclosure_id}", "Unknown bulb size.")
    existing = db.scalar(
        select(EnclosureLamp).where(
            EnclosureLamp.enclosure_id == enclosure_id, EnclosureLamp.name == name
        )
    )
    if existing is not None:
        existing.bulb_size_id = size_id
        db.commit()
        return flash_redirect(
            f"/enclosures/{enclosure_id}", f"Lamp {name} updated."
        )
    db.add(EnclosureLamp(enclosure_id=enclosure_id, name=name, bulb_size_id=size_id))
    db.commit()
    return flash_redirect(f"/enclosures/{enclosure_id}", f"Lamp {name} added.")


@router.post("/enclosures/{enclosure_id}/lamps/{lamp_id}/delete")
def lamp_delete(
    enclosure_id: int,
    lamp_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if user is None:
        return _login_redirect()
    if user.role == "viewer":
        return flash_redirect(f"/enclosures/{enclosure_id}", VIEWER_READONLY)
    enclosure = db.get(Enclosure, enclosure_id)
    if enclosure is None or not can_edit(db, user, enclosure):
        return flash_redirect("/enclosures", "Enclosure not found.")
    lamp = db.get(EnclosureLamp, lamp_id)
    if lamp is None or lamp.enclosure_id != enclosure_id:
        return flash_redirect(f"/enclosures/{enclosure_id}", "Lamp not found.")
    db.delete(lamp)
    db.commit()
    return flash_redirect(f"/enclosures/{enclosure_id}", f"Removed lamp {lamp.name}.")


@router.post("/enclosures/{enclosure_id}/bulb-change")
def enclosure_bulb_change(
    enclosure_id: int,
    bulb_size_id: str = Form(""),
    occurred_at: str = Form(""),
    notes: str = Form(""),
    quantity: str = Form("1"),
    deduct_stock: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    """Log a manual bulb change from the enclosure page. The bulb size is
    required; stock deduction is opt-in via the checkbox (default ON in the
    form); ``quantity`` is the number of bulbs replaced (blank/invalid falls
    back to 1)."""
    if user is None:
        return _login_redirect()
    if user.role == "viewer":
        return flash_redirect(f"/enclosures/{enclosure_id}", VIEWER_READONLY)
    enclosure = db.get(Enclosure, enclosure_id)
    if enclosure is None or not can_edit(db, user, enclosure):
        return flash_redirect("/enclosures", "Enclosure not found.")
    occurred_at = occurred_at.strip()
    if occurred_at and is_future_date(occurred_at):
        return flash_redirect(f"/enclosures/{enclosure_id}", "Date can't be in the future.")
    # The bulb size is required: reject empty/unresolvable rows before writing.
    size = db.get(FeederSize, int(bulb_size_id)) if bulb_size_id.strip().isdigit() else None
    if size is None:
        return flash_redirect(f"/enclosures/{enclosure_id}", "Choose a bulb size.")
    if size.is_archived or size.item is None or size.item.is_archived:
        return flash_redirect(f"/enclosures/{enclosure_id}", "Unknown bulb size.")
    try:
        qty = max(1, int(quantity.strip() or 1))
    except ValueError:
        qty = 1
    ok, message = record_bulb_change(
        db,
        enclosure=enclosure,
        bulb_size=size,
        user=user,
        date_str=occurred_at,
        notes=notes,
        quantity=qty,
        deduct=deduct_stock.strip() not in ("", "0", "false", "off"),
    )
    return flash_redirect(f"/enclosures/{enclosure_id}", message)


@router.post("/enclosures/{enclosure_id}/bulb-change/{change_id}/edit")
def enclosure_bulb_change_edit(
    enclosure_id: int,
    change_id: int,
    bulb_size_id: str = Form(""),
    occurred_at: str = Form(""),
    notes: str = Form(""),
    quantity: str = Form("1"),
    deduct_stock: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    """Update a logged bulb change from the enclosure page. The bulb size is
    required; stock is adjusted by the difference between the old and new
    deduction (see ``edit_bulb_change``); an out-of-stock edit is rejected
    without changes."""
    if user is None:
        return _login_redirect()
    if user.role == "viewer":
        return flash_redirect(f"/enclosures/{enclosure_id}", VIEWER_READONLY)
    enclosure = db.get(Enclosure, enclosure_id)
    if enclosure is None or not can_edit(db, user, enclosure):
        return flash_redirect("/enclosures", "Enclosure not found.")
    change = db.get(BulbChange, change_id)
    if change is None or change.enclosure_id != enclosure_id:
        return flash_redirect(f"/enclosures/{enclosure_id}", "Bulb change not found.")
    occurred_at = occurred_at.strip()
    if occurred_at and is_future_date(occurred_at):
        return flash_redirect(f"/enclosures/{enclosure_id}", "Date can't be in the future.")
    # The bulb size is required: reject empty/unresolvable rows before writing.
    size = db.get(FeederSize, int(bulb_size_id)) if bulb_size_id.strip().isdigit() else None
    if size is None:
        return flash_redirect(f"/enclosures/{enclosure_id}", "Choose a bulb size.")
    if size.is_archived or size.item is None or size.item.is_archived:
        return flash_redirect(f"/enclosures/{enclosure_id}", "Unknown bulb size.")
    try:
        qty = max(1, int(quantity.strip() or 1))
    except ValueError:
        qty = 1
    ok, message = edit_bulb_change(
        db,
        change=change,
        bulb_size=size,
        user=user,
        date_str=occurred_at,
        notes=notes,
        quantity=qty,
        deduct=deduct_stock.strip() not in ("", "0", "false", "off"),
    )
    return flash_redirect(f"/enclosures/{enclosure_id}", message)


@router.post("/enclosures/{enclosure_id}/bulb-change/{change_id}/delete")
def enclosure_bulb_change_delete(
    enclosure_id: int,
    change_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    """Delete a logged bulb change and return any deducted bulbs to stock."""
    if user is None:
        return _login_redirect()
    if user.role == "viewer":
        return flash_redirect(f"/enclosures/{enclosure_id}", VIEWER_READONLY)
    enclosure = db.get(Enclosure, enclosure_id)
    if enclosure is None or not can_edit(db, user, enclosure):
        return flash_redirect("/enclosures", "Enclosure not found.")
    change = db.get(BulbChange, change_id)
    if change is None or change.enclosure_id != enclosure_id:
        return flash_redirect(f"/enclosures/{enclosure_id}", "Bulb change not found.")
    message = delete_bulb_change(db, change, user)
    return flash_redirect(f"/enclosures/{enclosure_id}", message)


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

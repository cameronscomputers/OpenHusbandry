"""Reptile CRUD: list (search + species filter), create, edit, archive/delete.

Photo uploads are validated with Pillow (magic bytes + integrity), downscaled
to at most 1600px on the long edge, and saved as JPEG under /data/photos so
they survive container rebuilds.
"""
import io
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import func, or_, select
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
from ..models import Enclosure, Event, Reptile, ResourceShare, User, UserNotificationPref
from ..scoping import can_edit, can_manage, can_view, owner_display_name, scoped_filter, share_targets
from ..timeutil import local_today

from ..jinja import templates  # shared env — see app/jinja.py
from ..services.schedules import sync_default_feeder
from .schedules import _size_options, purge_schedules_for

router = APIRouter()

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_DIMENSION = 1600  # downscale anything larger, long edge

SEXES = ["male", "female", "unknown"]


def _parse_default_feeder(
    db: Session, user: User, size_raw: str, qty_raw: str
) -> tuple[int | None, int | None] | str:
    """Validate the default-feeder form fields.

    Returns ``(size_id, qty)`` — either may be None — or an error message
    when the size isn't one the user may pick (same list the form offers) or
    the quantity isn't a positive whole number.
    """
    size_raw = (size_raw or "").strip()
    qty_raw = (qty_raw or "").strip()
    size_id = int(size_raw) if size_raw.isdigit() else None
    if size_id is not None and size_id not in {
        sid for sid, _ in _size_options(db, user, exclude_category="Bulb")
    }:
        return "Default feeder size not found."
    if not qty_raw:
        return (size_id, None)
    if not qty_raw.isdigit():
        return "Default quantity must be a whole number."
    qty = int(qty_raw)
    if qty <= 0:
        return "Default quantity must be at least 1."
    return (size_id, qty)


def _login_redirect() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


def _render(request: Request, template: str, context: dict):
    """Render a page and clear the one-shot flash cookie (same pattern as /profile)."""
    flash = get_flash(request)
    response = templates.TemplateResponse(request, template, {**context, "flash": flash})
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


def _photo_url(photo_path: str | None) -> str | None:
    return f"/photos/{photo_path}" if photo_path else None


def _remove_photo_file(photo_path: str | None) -> None:
    """Best-effort delete of an uploaded photo (never fail a request over this)."""
    if not photo_path:
        return
    try:
        target = Path(get_settings().photos_dir) / Path(photo_path).name
        if target.is_file():
            target.unlink()
    except OSError:
        pass


def _save_photo(upload: UploadFile) -> str | None:
    """Validate + downscale the upload to JPEG. Returns the stored relative
    path, or None if the upload is absent or not a usable image."""
    data = upload.file.read()
    if not data:
        return None
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("Image is too large (10 MB max).")
    try:
        img = Image.open(io.BytesIO(data))
        img.verify()
    except (UnidentifiedImageError, OSError):
        raise ValueError("Not a valid image file.") from None
    # verify() leaves the image unusable — reopen from the bytes.
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img)
    if max(img.size) > MAX_DIMENSION:
        img.thumbnail((MAX_DIMENSION, MAX_DIMENSION), Image.LANCZOS)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    filename = f"reptile-{uuid.uuid4().hex}.jpg"
    img.save(
        Path(get_settings().photos_dir) / filename, "JPEG", quality=85, optimize=True
    )
    return filename


def _share_context(db: Session, user: User, reptile: Reptile) -> dict:
    """Context for the share controls on detail/edit pages."""
    can = can_edit(db, user, reptile)
    # Share management is owner-or-admin only (matching the POST guards).
    can_manage_shares = user.role == "admin" or reptile.owner_id == user.id
    shares = (
        db.scalars(
            select(ResourceShare).where(
                ResourceShare.resource_type == "reptile",
                ResourceShare.resource_id == reptile.id,
            )
        ).all()
        if can_view(db, user, reptile)
        else []
    )
    return {
        "shares": shares,
        "other_users": (
            share_targets(db, user, db.get(User, reptile.owner_id), shares)
            if can_manage_shares
            else []
        ),
        "can_manage_shares": can_manage_shares,
        "owner_name": owner_display_name(db, user, reptile),
    }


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


def _ownership_clause(user: User, ownership: str):
    """Filter clause for the list's ownership filter.

    ``owned`` keeps reptiles the user owns; ``shared`` keeps reptiles owned
    by someone else (``!=`` excludes NULL owners, so ownerless reptiles
    only appear under "All"). Returns None for "all".
    """
    if ownership == "owned":
        return Reptile.owner_id == user.id
    if ownership == "shared":
        return Reptile.owner_id != user.id
    return None


def _reptiles_query(
    q: str,
    species: str,
    include_inactive: bool,
    scope=None,
    user: User | None = None,
    ownership: str = "all",
):
    query = select(Reptile)
    if q:
        like = f"%{q.strip()}%"
        query = query.where(or_(Reptile.name.ilike(like), Reptile.species.ilike(like)))
    if species:
        query = query.where(func.lower(Reptile.species) == species.lower())
    if not include_inactive:
        query = query.where(Reptile.status == "active")
    if scope is not None:
        query = query.where(scope)
    ownership_clause = _ownership_clause(user, ownership) if user is not None else None
    if ownership_clause is not None:
        query = query.where(ownership_clause)
    return query.order_by(Reptile.name)


@router.get("/reptiles")
def reptile_list(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    q: str = "",
    species: str = "",
    location: str = "",
    include_inactive: bool = False,
    all_keepers: bool = Depends(get_all_keepers),
    ownership: str = "all",
):
    if user is None:
        return _login_redirect()
    scope = scoped_filter(Reptile, user, db, "reptile", all_keepers)
    reptiles = db.scalars(
        _reptiles_query(q, species, include_inactive, scope, user, ownership)
    ).all()
    # Effective location: the reptile's own free-text location, falling back
    # to the location of the enclosure it is housed in — the same rule the
    # list cards, the detail page, and the bulk page use. Dropdown and filter
    # share that one rule, so editing a reptile's location moves it fully off
    # the old one instead of leaving it matchable under both.
    enclosures_by_id = {
        e.id: e
        for e in db.scalars(select(Enclosure).where(Enclosure.id.is_not(None))).all()
    }

    def _effective_location(r):
        if r.location:
            return r.location
        if r.enclosure_id is not None:
            enc = enclosures_by_id.get(r.enclosure_id)
            if enc is not None:
                return enc.location
        return None

    locations = sorted(
        {loc for loc in (_effective_location(r) for r in reptiles) if loc}
    )
    if location:
        reptiles = [
            r for r in reptiles if _effective_location(r) == location
        ]
    # Species dropdown is driven strictly by the reptiles this user can see
    # (scope is None only for an admin viewing all keepers).
    species_query = select(Reptile.species).where(Reptile.species.is_not(None))
    if scope is not None:
        species_query = species_query.where(scope)
    all_species = [
        row[0]
        for row in db.execute(species_query.order_by(Reptile.species).distinct())
    ]
    # Remember the filtered list URL so the detail page's "All reptiles" back
    # link can return here with the filters (and scroll) intact. Only set when
    # a filter is actually active, to keep card URLs clean otherwise. Stored as
    # a full relative path so the detail route can validate it as-is (must
    # start with /reptiles, never //).
    has_filters = bool(q or species or location or include_inactive or ownership != "all")
    list_query = f"/reptiles?{request.url.query}" if has_filters and request.url.query else ""
    return _render(
        request,
        "reptiles.html",
        {
            "user": user,
            "settings": get_settings(),
            "reptiles": reptiles,
            "q": q,
            "species": species,
            "location": location,
            "all_locations": locations,
            "include_inactive": include_inactive,
            "all_species": all_species,
            "ownership": ownership,
            "list_query": list_query,
        },
    )


@router.get("/reptiles/new")
def reptile_new(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if user is None:
        return _login_redirect()
    if user.role == "viewer":
        return flash_redirect("/reptiles", VIEWER_READONLY)
    q = select(Enclosure)
    scope = scoped_filter(Enclosure, user, db, "enclosure")
    if scope is not None:
        q = q.where(scope)
    enclosures = db.scalars(q.order_by(Enclosure.name)).all()
    return _render(
        request,
        "reptile_form.html",
        {
            "user": user,
            "settings": get_settings(),
            "reptile": None,
            "enclosures": enclosures,
            "sizes": _size_options(db, user, exclude_category="Bulb"),
            "error": None,
        },
    )


@router.post("/reptiles")
def reptile_create(
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    name: str = Form(""),
    species: str = Form(""),
    morph: str = Form(""),
    sex: str = Form("unknown"),
    hatch_date: str = Form(""),
    acquired_date: str = Form(""),
    enclosure_id: str = Form(""),
    location: str = Form(""),
    status: str = Form("active"),
    notes: str = Form(""),
    default_feeder_size_id: str = Form(""),
    default_feeder_qty: str = Form(""),
    photo: UploadFile | None = File(None),
):
    if user is None:
        return _login_redirect()
    if user.role == "viewer":
        return flash_redirect("/reptiles", VIEWER_READONLY)
    name = name.strip()
    species = species.strip()
    if not name or not species:
        return flash_redirect("/reptiles/new", "Name and species are required.")
    if sex not in SEXES:
        sex = "unknown"
    if status not in ("active", "sold", "deceased"):
        status = "active"
    enc_id = int(enclosure_id) if enclosure_id.isdigit() else None
    default_size, default_qty = _parse_default_feeder(
        db, user, default_feeder_size_id, default_feeder_qty
    )
    if isinstance(default_size, str):
        return flash_redirect("/reptiles/new", default_size)
    try:
        photo_path = _save_photo(photo) if photo is not None else None
    except ValueError as exc:
        return flash_redirect("/reptiles/new", str(exc))
    reptile = Reptile(
        name=name,
        species=species,
        morph=morph.strip() or None,
        sex=sex,
        hatch_date=hatch_date or None,
        acquired_date=acquired_date or None,
        enclosure_id=enc_id,
        location=location.strip() or None,
        owner_id=user.id,
        photo_path=photo_path,
        status=status,
        notes=notes.strip() or None,
        default_feeder_size_id=default_size,
        default_feeder_qty=default_qty,
    )
    db.add(reptile)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        _remove_photo_file(photo_path)
        return flash_redirect("/reptiles", "A reptile with that name already exists.")
    return flash_redirect(f"/reptiles/{reptile.id}", f"Added {name}.")


@router.get("/reptiles/{reptile_id}")
def reptile_detail(
    request: Request,
    reptile_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    from_query: str = "",
):
    if user is None:
        return _login_redirect()
    reptile = db.get(Reptile, reptile_id)
    if reptile is None or not can_view(db, user, reptile):
        return flash_redirect("/reptiles", "Reptile not found.")
    # "All reptiles" back link: when we arrived from a filtered list (the card
    # link carries its query in ?from=), return there instead of the bare list
    # so filters survive. Only accept a relative /reptiles URL — never an
    # absolute or protocol-relative one (open-redirect guard).
    back_url = None
    if from_query.startswith("/reptiles") and not from_query.startswith("//"):
        back_url = from_query
    # Per-row change vs the previous chronological entry (the stats card above
    # covers change since the first entry).
    weights = sorted(reptile.weights, key=lambda w: w.weighed_at)
    weight_deltas: dict[int, tuple[float, float | None]] = {}
    prev = None
    for w in weights:
        if prev is not None:
            diff = round(w.grams - prev.grams, 1)
            pct = round(diff / prev.grams * 100, 1) if prev.grams else None
            weight_deltas[w.id] = (diff, pct)
        prev = w
    transfer_users = (
        db.scalars(
            select(User)
            .where(
                User.role.in_(("keeper", "admin")),
                User.id != user.id,
                User.id != reptile.owner_id,
            )
            .order_by(User.display_name)
        ).all()
        if user.role == "admin" or reptile.owner_id == user.id
        else []
    )
    return _render(
        request,
        "reptile_detail.html",
        {
            "user": user,
            "settings": get_settings(),
            "reptile": reptile,
            "today": local_today(),
            "weight_deltas": weight_deltas,
            "transfer_users": transfer_users,
            "can_transfer": bool(transfer_users),
            "back_url": back_url,
            # Lifecycle controls (archive toggle, mark sold/deceased, delete)
            # are owner-or-admin only; shared-access keepers cannot use them.
            "can_lifecycle": user.role == "admin" or reptile.owner_id == user.id,
            # Feeding rows get edit/delete when the user has write access
            # (owner, edit-share or admin).
            "can_edit_reptile": can_edit(db, user, reptile),
            "notify_enabled": _notify_enabled(db, user, "reptile", reptile.id),
            **_share_context(db, user, reptile),
        },
    )


@router.get("/reptiles/{reptile_id}/edit")
def reptile_edit(
    request: Request,
    reptile_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if user is None:
        return _login_redirect()
    if user.role == "viewer":
        return flash_redirect("/reptiles", VIEWER_READONLY)
    reptile = db.get(Reptile, reptile_id)
    if reptile is None or not can_view(db, user, reptile):
        return flash_redirect("/reptiles", "Reptile not found.")
    q = select(Enclosure)
    scope = scoped_filter(Enclosure, user, db, "enclosure")
    if scope is not None:
        q = q.where(scope)
    enclosures = db.scalars(q.order_by(Enclosure.name)).all()
    return _render(
        request,
        "reptile_form.html",
        {
            "user": user,
            "settings": get_settings(),
            "reptile": reptile,
            "enclosures": enclosures,
            "sizes": _size_options(db, user, exclude_category="Bulb"),
            "error": None,
            "can_edit_reptile": can_edit(db, user, reptile),
            **_share_context(db, user, reptile),
        },
    )


@router.post("/reptiles/{reptile_id}")
def reptile_update(
    reptile_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    name: str = Form(""),
    species: str = Form(""),
    morph: str = Form(""),
    sex: str = Form("unknown"),
    hatch_date: str = Form(""),
    acquired_date: str = Form(""),
    enclosure_id: str = Form(""),
    location: str = Form(""),
    status: str = Form("active"),
    notes: str = Form(""),
    default_feeder_size_id: str = Form(""),
    default_feeder_qty: str = Form(""),
    photo: UploadFile | None = File(None),
    remove_photo: bool = Form(False),
):
    if user is None:
        return _login_redirect()
    if user.role == "viewer":
        return flash_redirect("/reptiles", VIEWER_READONLY)
    reptile = db.get(Reptile, reptile_id)
    if reptile is None or not can_edit(db, user, reptile):
        return flash_redirect("/reptiles", "Reptile not found.")
    name = name.strip()
    species = species.strip()
    if not name or not species:
        return flash_redirect(
            f"/reptiles/{reptile_id}/edit", "Name and species are required."
        )
    if sex not in SEXES:
        sex = "unknown"
    if status not in ("active", "sold", "deceased"):
        status = "active"
    default_size, default_qty = _parse_default_feeder(
        db, user, default_feeder_size_id, default_feeder_qty
    )
    if isinstance(default_size, str):
        return flash_redirect(f"/reptiles/{reptile_id}/edit", default_size)
    if status != reptile.status:
        # Lifecycle transitions keep housing and status metadata consistent:
        # leaving "active" unhouses the reptile and records when it happened.
        if status in ("sold", "deceased"):
            reptile.enclosure_id = None
            reptile.status_date = reptile.status_date or local_today()
            # A reptile leaving the collection has no care schedules: purge
            # them so they don't render "Unknown reptile" or keep alerting.
            purge_schedules_for(db, "reptile", [reptile_id])
        elif status == "active":
            reptile.status_date = None
            reptile.status_notes = None

    # Photo handling: replace > keep > remove. Old photo files are only
    # deleted after a successful commit, so a rollback (e.g. duplicate name)
    # never leaves photo_path pointing at a file that no longer exists.
    stale_photo = None
    saved_photo = None
    if photo is not None:
        try:
            new_path = _save_photo(photo)
        except ValueError as exc:
            return flash_redirect(f"/reptiles/{reptile_id}/edit", str(exc))
        if new_path is not None:
            # _save_photo returns None for an empty/blank upload: that means
            # "keep the current photo", not "delete it".
            stale_photo = reptile.photo_path
            saved_photo = new_path
            reptile.photo_path = new_path
    elif remove_photo:
        stale_photo = reptile.photo_path
        reptile.photo_path = None

    reptile.name = name
    reptile.species = species
    reptile.morph = morph.strip() or None
    reptile.sex = sex
    reptile.hatch_date = hatch_date or None
    reptile.acquired_date = acquired_date or None
    reptile.enclosure_id = int(enclosure_id) if enclosure_id.isdigit() else None
    reptile.location = location.strip() or None
    reptile.status = status
    reptile.notes = notes.strip() or None
    reptile.default_feeder_size_id = default_size
    reptile.default_feeder_qty = default_qty
    # Keep the reptile's active feeding schedules in step with the new
    # profile default (staged; committed with the rest below).
    sync_default_feeder(db, reptile)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # Rollback restores the old photo_path in the DB; drop the newly
        # saved file so it doesn't linger orphaned in /data/photos.
        _remove_photo_file(saved_photo)
        return flash_redirect(
            f"/reptiles/{reptile_id}/edit", "A reptile with that name already exists."
        )
    _remove_photo_file(stale_photo)
    return flash_redirect(f"/reptiles/{reptile_id}", f"Updated {name}.")


@router.post("/reptiles/{reptile_id}/archive")
def reptile_archive(
    reptile_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """Toggle active <-> deceased; photo and history are kept.

    Gated to owners and admins only: shared-access keepers cannot change
    a reptile's status.
    """
    reptile = db.get(Reptile, reptile_id)
    if reptile is None or not (user.role == "admin" or reptile.owner_id == user.id):
        return flash_redirect("/reptiles", "Reptile not found.")
    if reptile.status == "active":
        reptile.status = "deceased"
        reptile.enclosure_id = None
        reptile.status_date = reptile.status_date or local_today()
        # Purge the deceased reptile's care schedules (they would otherwise
        # keep firing alerts); history rows (feedings, events) are kept.
        purge_schedules_for(db, "reptile", [reptile_id])
        message = f"Marked {reptile.name} as deceased."
    else:
        reptile.status = "active"
        reptile.status_date = None
        reptile.status_notes = None
        message = f"Marked {reptile.name} as active."
    db.commit()
    return flash_redirect(f"/reptiles/{reptile_id}", message)


def _mark_status(reptile_id: int, db: Session, user: User, status: str, date: str, notes: str):
    """Shared body for mark-sold / mark-deceased: unhouses the reptile and
    records when (and why) it happened. Gated to owners and admins only."""
    reptile = db.get(Reptile, reptile_id)
    if reptile is None or not (user.role == "admin" or reptile.owner_id == user.id):
        return flash_redirect("/reptiles", "Reptile not found.")
    reptile.status = status
    reptile.enclosure_id = None
    reptile.status_date = date.strip() or local_today()
    reptile.status_notes = notes.strip() or None
    # Both statuses mean the reptile left the collection: purge its care
    # schedules so they don't keep alerting (history rows are kept).
    purge_schedules_for(db, "reptile", [reptile_id])
    db.commit()
    return flash_redirect(f"/reptiles/{reptile_id}", f"Marked {reptile.name} as {status}.")


@router.post("/reptiles/{reptile_id}/mark-sold")
def reptile_mark_sold(
    reptile_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    date: str = Form(""),
    notes: str = Form(""),
):
    """Mark sold with an optional date and buyer note. Gated to owners and
    admins only."""
    return _mark_status(reptile_id, db, user, "sold", date, notes)


@router.post("/reptiles/{reptile_id}/mark-deceased")
def reptile_mark_deceased(
    reptile_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    date: str = Form(""),
    notes: str = Form(""),
):
    """Mark deceased with an optional date and note. Gated to owners and
    admins only."""
    return _mark_status(reptile_id, db, user, "deceased", date, notes)


@router.post("/reptiles/{reptile_id}/transfer")
def reptile_transfer(
    reptile_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    target_user_id: int = Form(...),
):
    """Transfer ownership to another keeper or admin; logs a care event.

    Gated to owners and admins only. If the new owner can't access the
    current enclosure (not the owner, no share, not admin) the reptile is
    unhoused.
    """
    reptile = db.get(Reptile, reptile_id)
    if reptile is None or not (user.role == "admin" or reptile.owner_id == user.id):
        return flash_redirect("/reptiles", "Reptile not found.")
    target = db.get(User, target_user_id)
    if target is None or target.role not in ("keeper", "admin"):
        return flash_redirect(f"/reptiles/{reptile_id}", "Transfer needs a keeper or admin.")
    target_name = target.display_name or target.email
    if target.id == reptile.owner_id:
        return flash_redirect(
            f"/reptiles/{reptile_id}", f"{target_name} already owns this reptile."
        )
    enclosure_id = reptile.enclosure_id
    if enclosure_id is not None and target.role != "admin":
        enclosure = db.get(Enclosure, enclosure_id)
        has_access = enclosure is not None and (
            enclosure.owner_id == target.id
            or db.scalar(
                select(ResourceShare.id).where(
                    ResourceShare.resource_type == "enclosure",
                    ResourceShare.resource_id == enclosure.id,
                    ResourceShare.shared_with_user_id == target.id,
                )
            ) is not None
        )
        if not has_access:
            enclosure_id = None
    reptile.enclosure_id = enclosure_id
    actor_name = user.display_name or user.email
    db.add(
        Event(
            reptile_id=reptile.id,
            event_type="transfer",
            notes=f"Ownership transferred to {target_name} by {actor_name}.",
            user_id=user.id,
        )
    )
    reptile.owner_id = target.id
    db.commit()
    return flash_redirect(f"/reptiles/{reptile_id}", f"Transferred {reptile.name} to {target_name}.")


@router.post("/reptiles/{reptile_id}/share")
def reptile_share(
    reptile_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    user_id: int = Form(...),
    permission: str = Form("view"),
):
    if user is None:
        return _login_redirect()
    if permission not in ("view", "edit"):
        permission = "view"
    reptile = db.get(Reptile, reptile_id)
    if reptile is None or not can_view(db, user, reptile):
        return flash_redirect("/reptiles", "Reptile not found.")
    if not (user.role == "admin" or reptile.owner_id == user.id):
        return flash_redirect(
            f"/reptiles/{reptile_id}", "Only the owner or an admin can manage shares."
        )
    target = db.get(User, user_id)
    if target is None:
        return flash_redirect(f"/reptiles/{reptile_id}", "Unknown user.")
    if target.id == reptile.owner_id:
        return flash_redirect(
            f"/reptiles/{reptile_id}",
            f"{target.display_name or target.email} already owns this reptile.",
        )
    existing = db.scalar(
        select(ResourceShare).where(
            ResourceShare.resource_type == "reptile",
            ResourceShare.resource_id == reptile.id,
            ResourceShare.shared_with_user_id == user_id,
        )
    )
    if existing:
        existing.permission = permission
        message = f"Updated share: {target.display_name or target.email} can now {permission} this reptile."
    else:
        db.add(
            ResourceShare(
                resource_type="reptile",
                resource_id=reptile.id,
                shared_with_user_id=user_id,
                permission=permission,
            )
        )
        message = f"Shared with {target.display_name or target.email} ({permission})."
    db.commit()
    return flash_redirect(f"/reptiles/{reptile_id}", message)


@router.post("/reptiles/{reptile_id}/unshare")
def reptile_unshare(
    reptile_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    user_id: int = Form(...),
):
    if user is None:
        return _login_redirect()
    reptile = db.get(Reptile, reptile_id)
    if reptile is None or not can_view(db, user, reptile):
        return flash_redirect("/reptiles", "Reptile not found.")
    if not (user.role == "admin" or reptile.owner_id == user.id):
        return flash_redirect(
            f"/reptiles/{reptile_id}", "Only the owner or an admin can manage shares."
        )
    share = db.scalar(
        select(ResourceShare).where(
            ResourceShare.resource_type == "reptile",
            ResourceShare.resource_id == reptile.id,
            ResourceShare.shared_with_user_id == user_id,
        )
    )
    if share is not None:
        db.delete(share)
        db.commit()
        message = "Share removed."
    else:
        message = "No share to remove."
    return flash_redirect(f"/reptiles/{reptile_id}", message)


@router.post("/reptiles/{reptile_id}/delete")
def reptile_delete(
    reptile_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """Hard delete: removes the record and its photo.

    Gated to owners and admins: other keepers can't delete someone else's
    reptile, and viewers are read-only.
    """
    reptile = db.get(Reptile, reptile_id)
    if reptile is None or (reptile.owner_id != user.id and user.role != "admin"):
        return flash_redirect("/reptiles", "Reptile not found.")
    name = reptile.name
    photo_path = reptile.photo_path
    # Polymorphic schedule targets have no FK, so purge them explicitly.
    purge_schedules_for(db, "reptile", [reptile_id])
    db.delete(reptile)
    db.commit()
    _remove_photo_file(photo_path)
    return flash_redirect("/reptiles", f"Deleted {name}.")


@router.post("/reptiles/{reptile_id}/notify")
def reptile_notify_toggle(
    reptile_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    enabled: str = Form("1"),
):
    """Toggle this user's alerts for this reptile.

    Anyone who can view the reptile may mute their own notifications for
    it (including via a share); a row only ever exists when muted.
    """
    if user is None:
        return _login_redirect()
    reptile = db.get(Reptile, reptile_id)
    if reptile is None or not can_view(db, user, reptile):
        return flash_redirect("/reptiles", "Reptile not found.")
    pref = db.scalar(
        select(UserNotificationPref).where(
            UserNotificationPref.user_id == user.id,
            UserNotificationPref.resource_type == "reptile",
            UserNotificationPref.resource_id == reptile_id,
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
                resource_type="reptile",
                resource_id=reptile_id,
                enabled=False,
            )
        )
    else:
        pref.enabled = False
    db.commit()
    state = "on" if turning_on else "off"
    return flash_redirect(
        f"/reptiles/{reptile_id}", f"Notifications for {reptile.name} turned {state} for you."
    )

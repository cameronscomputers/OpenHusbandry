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
from fastapi.templating import Jinja2Templates
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..auth import FLASH_COOKIE, flash_redirect, get_current_user, get_flash, require_writer
from ..config import get_settings
from ..database import get_db
from ..models import Enclosure, Reptile, User
from ..timeutil import local_today

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_DIMENSION = 1600  # downscale anything larger, long edge

SEXES = ["male", "female", "unknown"]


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


def _reptiles_query(q: str, species: str, include_deceased: bool):
    query = select(Reptile)
    if q:
        like = f"%{q.strip()}%"
        query = query.where(or_(Reptile.name.ilike(like), Reptile.species.ilike(like)))
    if species:
        query = query.where(func.lower(Reptile.species) == species.lower())
    if not include_deceased:
        query = query.where(Reptile.status == "active")
    return query.order_by(Reptile.name)


@router.get("/reptiles")
def reptile_list(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    q: str = "",
    species: str = "",
    include_deceased: bool = False,
):
    if user is None:
        return _login_redirect()
    reptiles = db.scalars(_reptiles_query(q, species, include_deceased)).all()
    all_species = [
        row[0]
        for row in db.execute(
            select(Reptile.species)
            .where(Reptile.species.is_not(None))
            .order_by(Reptile.species)
            .distinct()
        )
    ]
    return _render(
        request,
        "reptiles.html",
        {
            "user": user,
            "settings": get_settings(),
            "reptiles": reptiles,
            "q": q,
            "species": species,
            "all_species": all_species,
            "include_deceased": include_deceased,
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
    enclosures = db.scalars(select(Enclosure).order_by(Enclosure.name)).all()
    return _render(
        request,
        "reptile_form.html",
        {
            "user": user,
            "settings": get_settings(),
            "reptile": None,
            "enclosures": enclosures,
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
    status: str = Form("active"),
    notes: str = Form(""),
    photo: UploadFile | None = File(None),
):
    if user is None:
        return _login_redirect()
    name = name.strip()
    species = species.strip()
    if not name or not species:
        return flash_redirect("/reptiles/new", "Name and species are required.")
    if sex not in SEXES:
        sex = "unknown"
    if status not in ("active", "deceased"):
        status = "active"
    enc_id = int(enclosure_id) if enclosure_id.isdigit() else None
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
        photo_path=photo_path,
        status=status,
        notes=notes.strip() or None,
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
):
    if user is None:
        return _login_redirect()
    reptile = db.get(Reptile, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", "Reptile not found.")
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
    return _render(
        request,
        "reptile_detail.html",
        {
            "user": user,
            "settings": get_settings(),
            "reptile": reptile,
            "today": local_today(),
            "weight_deltas": weight_deltas,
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
    reptile = db.get(Reptile, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", "Reptile not found.")
    enclosures = db.scalars(select(Enclosure).order_by(Enclosure.name)).all()
    return _render(
        request,
        "reptile_form.html",
        {
            "user": user,
            "settings": get_settings(),
            "reptile": reptile,
            "enclosures": enclosures,
            "error": None,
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
    status: str = Form("active"),
    notes: str = Form(""),
    photo: UploadFile | None = File(None),
    remove_photo: bool = Form(False),
):
    if user is None:
        return _login_redirect()
    reptile = db.get(Reptile, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", "Reptile not found.")
    name = name.strip()
    species = species.strip()
    if not name or not species:
        return flash_redirect(
            f"/reptiles/{reptile_id}/edit", "Name and species are required."
        )
    if sex not in SEXES:
        sex = "unknown"
    if status not in ("active", "deceased"):
        status = "active"

    # Photo handling: replace > keep > remove
    if photo is not None:
        try:
            new_path = _save_photo(photo)
        except ValueError as exc:
            return flash_redirect(f"/reptiles/{reptile_id}/edit", str(exc))
        _remove_photo_file(reptile.photo_path)
        reptile.photo_path = new_path
    elif remove_photo:
        _remove_photo_file(reptile.photo_path)
        reptile.photo_path = None

    reptile.name = name
    reptile.species = species
    reptile.morph = morph.strip() or None
    reptile.sex = sex
    reptile.hatch_date = hatch_date or None
    reptile.acquired_date = acquired_date or None
    reptile.enclosure_id = int(enclosure_id) if enclosure_id.isdigit() else None
    reptile.status = status
    reptile.notes = notes.strip() or None
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect(
            f"/reptiles/{reptile_id}/edit", "A reptile with that name already exists."
        )
    return flash_redirect(f"/reptiles/{reptile_id}", f"Updated {name}.")


@router.post("/reptiles/{reptile_id}/archive")
def reptile_archive(
    reptile_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """Toggle active <-> deceased; photo and history are kept.

    Gated to admin/keeper (M5): viewers are read-only.
    """
    reptile = db.get(Reptile, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", "Reptile not found.")
    if reptile.status == "active":
        reptile.status = "deceased"
        message = f"Marked {reptile.name} as deceased."
    else:
        reptile.status = "active"
        message = f"Marked {reptile.name} as active."
    db.commit()
    return flash_redirect(f"/reptiles/{reptile_id}", message)


@router.post("/reptiles/{reptile_id}/delete")
def reptile_delete(
    reptile_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """Hard delete: removes the record and its photo.

    Gated to admin/keeper (M5): viewers are read-only.
    """
    reptile = db.get(Reptile, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", "Reptile not found.")
    name = reptile.name
    photo_path = reptile.photo_path
    db.delete(reptile)
    db.commit()
    _remove_photo_file(photo_path)
    return flash_redirect("/reptiles", f"Deleted {name}.")

"""Enclosure CRUD: list, create, edit, delete, and per-enclosure detail view."""
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..auth import FLASH_COOKIE, flash_redirect, get_current_user, get_flash
from ..config import get_settings
from ..database import get_db
from ..models import Enclosure, User
from ..timeutil import local_today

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
        {"user": user, "settings": get_settings(), "enclosures": enclosures},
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
    return _render(
        request,
        "enclosure_detail.html",
        {
            "user": user,
            "settings": get_settings(),
            "enclosure": enclosure,
            "reptiles": reptiles,
            "today": local_today(),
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

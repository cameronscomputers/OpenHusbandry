"""Weight entries, shed records, and health/care events for a reptile (M4).

Shed records pair an ``events`` row (``shed_complete`` / ``shed_incomplete``)
with a child ``sheds`` row in one transaction. The timeline row is the
parent: ``sheds.event_id`` is UNIQUE, the FK cascades, and ``Event.shed``
carries ``delete-orphan``, so deleting the record always removes both rows.
"""
from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..auth import FLASH_COOKIE, flash_redirect, get_flash, require_writer
from ..config import get_settings
from ..database import get_db
from ..models import Event, Reptile, Shed, User, Weight
from ..scoping import can_edit
from ..timeutil import is_future_date, local_today
from ..jinja import templates  # shared env — see app/jinja.py

router = APIRouter()


def _render(request: Request, template: str, context: dict):
    """Render a page and clear the one-shot flash cookie (same pattern as /profile)."""
    flash = get_flash(request)
    response = templates.TemplateResponse(request, template, {**context, "flash": flash})
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


def _editable_reptile(db: Session, user: User, reptile_id: int):
    """Return ``(reptile, error)`` for an edit route's permission gate.

    ``(None, "Reptile not found.")`` when the reptile doesn't exist;
    ``(reptile, None)`` when the user may edit it. Viewers are bounced by
    ``require_writer``; this covers the keeper/admin case — the reptile must
    be owned or shared with ``edit`` (or the user is an admin), same rule as
    feeding edits.
    """
    reptile = db.get(Reptile, reptile_id)
    if reptile is None:
        return None, "Reptile not found."
    if not can_edit(db, user, reptile):
        return None, "You don't have permission to edit this entry."
    return reptile, None

# Form values -> stored event_type (the events CHECK constraint).
EVENT_TYPES = [
    ("vet_visit", "Vet visit"),
    ("medication", "Medication"),
    ("fecal_exam", "Fecal exam"),
    ("cleaning", "Cleaning"),
    ("water_change", "Water change"),
    ("handling", "Handling"),
    ("note", "Note"),
]
EVENT_TYPE_MAP = {
    "vet_visit": "vet",
    "medication": "medication",
    "fecal_exam": "fecal",
    "cleaning": "cleaning",
    "water_change": "water_change",
    "handling": "handling",
    "note": "health_note",
}
# Reverse of EVENT_TYPE_MAP — stored event_type -> form value (edit-form prefill).
EVENT_FORM_MAP = {stored: form for form, stored in EVENT_TYPE_MAP.items()}

SHED_QUALITIES = ["complete", "incomplete"]
SHED_DIFFICULTIES = ["easy", "moderate", "hard"]


# ---------- Weights ----------


@router.post("/reptiles/{reptile_id}/weights")
def weight_create(
    reptile_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    weighed_at: str = Form(""),
    grams: str = Form(""),
    notes: str = Form(""),
):
    reptile = db.get(Reptile, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", "Reptile not found.")
    weighed_at = weighed_at.strip()
    if not weighed_at:
        return flash_redirect(f"/reptiles/{reptile.id}", "Pick a weighing date.")
    if is_future_date(weighed_at):
        return flash_redirect(f"/reptiles/{reptile.id}", "Weighing date can't be in the future.")
    try:
        grams_float = float(grams)
    except ValueError:
        return flash_redirect(f"/reptiles/{reptile.id}", "Grams must be a number.")
    if grams_float <= 0:
        return flash_redirect(f"/reptiles/{reptile.id}", "Grams must be greater than zero.")

    weight = Weight(
        reptile_id=reptile.id,
        grams=grams_float,
        weighed_at=weighed_at,
        notes=notes.strip() or None,
        user_id=user.id,
    )
    db.add(weight)
    try:
        db.commit()
    except IntegrityError:
        # UNIQUE(reptile_id, weighed_at) — one entry per weighing moment/day.
        db.rollback()
        return flash_redirect(
            f"/reptiles/{reptile.id}",
            f"There's already a weight entry for {weighed_at} — delete it first.",
        )
    return flash_redirect(f"/reptiles/{reptile.id}", f"Logged {grams_float:g} g on {weighed_at}.")


@router.post("/reptiles/{reptile_id}/weights/{weight_id}/delete")
def weight_delete(
    reptile_id: int,
    weight_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    reptile = db.get(Reptile, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", "Reptile not found.")
    weight = db.get(Weight, weight_id)
    if weight is None or weight.reptile_id != reptile.id:
        return flash_redirect(f"/reptiles/{reptile.id}", "Weight entry not found.")
    db.delete(weight)
    db.commit()
    return flash_redirect(f"/reptiles/{reptile.id}", "Weight entry deleted.")


@router.get("/reptiles/{reptile_id}/weights/{weight_id}/edit")
def weight_edit(
    request: Request,
    reptile_id: int,
    weight_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """Historical correction — edit a logged weight entry (same rule as feeding edits)."""
    reptile, error = _editable_reptile(db, user, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", error)
    weight = db.get(Weight, weight_id)
    if weight is None or weight.reptile_id != reptile.id:
        return flash_redirect(f"/reptiles/{reptile.id}", "Weight entry not found.")
    return _render(
        request,
        "care_log_edit.html",
        {
            "user": user,
            "settings": get_settings(),
            "kind": "weight",
            "title": f"Edit weight entry — {reptile.name}",
            "reptile": reptile,
            "weight": weight,
            "today": local_today(),
            "error": None,
        },
    )


@router.post("/reptiles/{reptile_id}/weights/{weight_id}/edit")
def weight_update(
    reptile_id: int,
    weight_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    weighed_at: str = Form(""),
    grams: str = Form(""),
    notes: str = Form(""),
):
    """Save a corrected weight entry. Only this row is touched."""
    reptile, error = _editable_reptile(db, user, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", error)
    weight = db.get(Weight, weight_id)
    edit_url = f"/reptiles/{reptile_id}/weights/{weight_id}/edit"
    if weight is None or weight.reptile_id != reptile.id:
        return flash_redirect(f"/reptiles/{reptile.id}", "Weight entry not found.")
    weighed_at = weighed_at.strip()
    if not weighed_at:
        return flash_redirect(edit_url, "Pick a weighing date.")
    if is_future_date(weighed_at):
        return flash_redirect(edit_url, "Weighing date can't be in the future.")
    try:
        grams_float = float(grams)
    except ValueError:
        return flash_redirect(edit_url, "Grams must be a number.")
    if grams_float <= 0:
        return flash_redirect(edit_url, "Grams must be greater than zero.")

    weight.grams = grams_float
    weight.weighed_at = weighed_at
    weight.notes = notes.strip() or None
    try:
        db.commit()
    except IntegrityError:
        # UNIQUE(reptile_id, weighed_at) — another entry already uses this date.
        db.rollback()
        return flash_redirect(
            edit_url,
            f"There's already a weight entry for {weighed_at} — pick a different date.",
        )
    return flash_redirect(f"/reptiles/{reptile.id}", "Weight entry updated.")


# ---------- Sheds ----------


@router.post("/reptiles/{reptile_id}/sheds")
def shed_create(
    reptile_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    occurred_at: str = Form(""),
    quality: str = Form("complete"),
    duration_days: str = Form(""),
    difficulty: str = Form(""),
    assisted: str = Form(""),
    notes: str = Form(""),
):
    reptile = db.get(Reptile, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", "Reptile not found.")
    occurred_at = occurred_at.strip()
    if not occurred_at:
        return flash_redirect(f"/reptiles/{reptile.id}", "Pick a shed date.")
    if is_future_date(occurred_at):
        return flash_redirect(f"/reptiles/{reptile.id}", "Shed date can't be in the future.")
    if quality not in SHED_QUALITIES:
        quality = "complete"
    difficulty = difficulty or None
    if difficulty not in SHED_DIFFICULTIES:
        difficulty = None
    duration_int: int | None = None
    if duration_days.strip():
        try:
            duration_int = int(duration_days)
        except ValueError:
            return flash_redirect(
                f"/reptiles/{reptile.id}", "Duration must be a whole number of days."
            )
        if duration_int < 0:
            return flash_redirect(
                f"/reptiles/{reptile.id}", "Duration can't be negative."
            )

    event = Event(
        reptile_id=reptile.id,
        event_type=f"shed_{quality}",
        occurred_at=occurred_at,
        notes=notes.strip() or None,
        user_id=user.id,
    )
    # One transaction: the timeline row and its detail row commit together.
    shed = Shed(
        quality=quality,
        duration_days=duration_int,
        difficulty=difficulty,
        assisted=assisted.strip() in ("on", "1", "true", "yes"),
        event=event,
    )
    db.add(event)
    db.add(shed)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect(f"/reptiles/{reptile.id}", "Could not record the shed.")
    return flash_redirect(
        f"/reptiles/{reptile.id}",
        f"Logged a {'complete' if quality == 'complete' else 'incomplete'} shed on {occurred_at}.",
    )


@router.post("/reptiles/{reptile_id}/sheds/{shed_id}/delete")
def shed_delete(
    reptile_id: int,
    shed_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    reptile = db.get(Reptile, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", "Reptile not found.")
    shed = db.get(Shed, shed_id)
    if shed is None or shed.event.reptile_id != reptile.id:
        return flash_redirect(f"/reptiles/{reptile.id}", "Shed not found.")
    # Delete the parent events row: the child sheds row follows via the
    # delete-orphan cascade on Event.shed (and the FK ON DELETE CASCADE).
    db.delete(shed.event)
    db.commit()
    return flash_redirect(f"/reptiles/{reptile.id}", "Shed deleted.")


@router.get("/reptiles/{reptile_id}/sheds/{shed_id}/edit")
def shed_edit(
    request: Request,
    reptile_id: int,
    shed_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """Historical correction — edit a shed record (parent event + child sheds row)."""
    reptile, error = _editable_reptile(db, user, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", error)
    shed = db.get(Shed, shed_id)
    if shed is None or shed.event.reptile_id != reptile.id:
        return flash_redirect(f"/reptiles/{reptile.id}", "Shed not found.")
    return _render(
        request,
        "care_log_edit.html",
        {
            "user": user,
            "settings": get_settings(),
            "kind": "shed",
            "title": f"Edit shed record — {reptile.name}",
            "reptile": reptile,
            "shed": shed,
            "shed_qualities": SHED_QUALITIES,
            "shed_difficulties": SHED_DIFFICULTIES,
            "today": local_today(),
            "error": None,
        },
    )


@router.post("/reptiles/{reptile_id}/sheds/{shed_id}/edit")
def shed_update(
    reptile_id: int,
    shed_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    occurred_at: str = Form(""),
    quality: str = Form("complete"),
    duration_days: str = Form(""),
    difficulty: str = Form(""),
    assisted: str = Form(""),
    notes: str = Form(""),
):
    """Save a corrected shed record. Both rows (event + shed) commit together;
    the parent event_type tracks the quality, same as on create."""
    reptile, error = _editable_reptile(db, user, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", error)
    shed = db.get(Shed, shed_id)
    edit_url = f"/reptiles/{reptile_id}/sheds/{shed_id}/edit"
    if shed is None or shed.event.reptile_id != reptile.id:
        return flash_redirect(f"/reptiles/{reptile.id}", "Shed not found.")
    occurred_at = occurred_at.strip()
    if not occurred_at:
        return flash_redirect(edit_url, "Pick a shed date.")
    if is_future_date(occurred_at):
        return flash_redirect(edit_url, "Shed date can't be in the future.")
    if quality not in SHED_QUALITIES:
        quality = "complete"
    if difficulty not in SHED_DIFFICULTIES:
        difficulty = None
    duration_int: int | None = None
    if duration_days.strip():
        try:
            duration_int = int(duration_days)
        except ValueError:
            return flash_redirect(edit_url, "Duration must be a whole number of days.")
        if duration_int < 0:
            return flash_redirect(edit_url, "Duration can't be negative.")

    event = shed.event
    event.occurred_at = occurred_at
    event.event_type = f"shed_{quality}"
    event.notes = notes.strip() or None
    shed.quality = quality
    shed.duration_days = duration_int
    shed.difficulty = difficulty
    shed.assisted = assisted.strip() in ("on", "1", "true", "yes")
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect(edit_url, "Could not save the shed record.")
    return flash_redirect(f"/reptiles/{reptile.id}", "Shed record updated.")


# ---------- Health & care events ----------


@router.post("/reptiles/{reptile_id}/events")
def event_create(
    reptile_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    event_type: str = Form("note"),
    occurred_at: str = Form(""),
    notes: str = Form(""),
):
    reptile = db.get(Reptile, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", "Reptile not found.")
    occurred_at = occurred_at.strip()
    if not occurred_at:
        return flash_redirect(f"/reptiles/{reptile.id}", "Pick a date.")
    if is_future_date(occurred_at):
        return flash_redirect(f"/reptiles/{reptile.id}", "Date can't be in the future.")
    stored_type = EVENT_TYPE_MAP.get(event_type, "health_note")

    event = Event(
        reptile_id=reptile.id,
        event_type=stored_type,
        occurred_at=occurred_at,
        notes=notes.strip() or None,
        user_id=user.id,
    )
    db.add(event)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect(f"/reptiles/{reptile.id}", "Could not record the event.")
    return flash_redirect(f"/reptiles/{reptile.id}", "Event logged.")


@router.post("/reptiles/{reptile_id}/events/{event_id}/delete")
def event_delete(
    reptile_id: int,
    event_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    reptile = db.get(Reptile, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", "Reptile not found.")
    event = db.get(Event, event_id)
    if event is None or event.reptile_id != reptile.id:
        return flash_redirect(f"/reptiles/{reptile.id}", "Event not found.")
    # Shed-type events have a child sheds row; the delete-orphan cascade on
    # Event.shed removes it together with the event.
    db.delete(event)
    db.commit()
    return flash_redirect(f"/reptiles/{reptile.id}", "Event deleted.")


@router.get("/reptiles/{reptile_id}/events/{event_id}/edit")
def event_edit(
    request: Request,
    reptile_id: int,
    event_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """Historical correction — edit a health/care timeline event.

    Shed-type events are edited from the Sheds tab instead (they carry a
    child ``sheds`` row with more detail to correct).
    """
    reptile, error = _editable_reptile(db, user, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", error)
    event = db.get(Event, event_id)
    if event is None or event.reptile_id != reptile.id:
        return flash_redirect(f"/reptiles/{reptile.id}", "Event not found.")
    if event.shed is not None:
        return flash_redirect(
            f"/reptiles/{reptile.id}",
            "Shed records are edited from the Sheds tab.",
        )
    return _render(
        request,
        "care_log_edit.html",
        {
            "user": user,
            "settings": get_settings(),
            "kind": "event",
            "title": f"Edit event — {reptile.name}",
            "reptile": reptile,
            "event": event,
            "event_types": EVENT_TYPES,
            "selected_event_type": EVENT_FORM_MAP.get(event.event_type, "note"),
            "today": local_today(),
            "error": None,
        },
    )


@router.post("/reptiles/{reptile_id}/events/{event_id}/edit")
def event_update(
    reptile_id: int,
    event_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    event_type: str = Form("note"),
    occurred_at: str = Form(""),
    notes: str = Form(""),
):
    """Save a corrected health/care event. Only this row is touched."""
    reptile, error = _editable_reptile(db, user, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", error)
    event = db.get(Event, event_id)
    edit_url = f"/reptiles/{reptile_id}/events/{event_id}/edit"
    if event is None or event.reptile_id != reptile.id:
        return flash_redirect(f"/reptiles/{reptile.id}", "Event not found.")
    if event.shed is not None:
        return flash_redirect(
            f"/reptiles/{reptile.id}",
            "Shed records are edited from the Sheds tab.",
        )
    occurred_at = occurred_at.strip()
    if not occurred_at:
        return flash_redirect(edit_url, "Pick a date.")
    if is_future_date(occurred_at):
        return flash_redirect(edit_url, "Date can't be in the future.")
    stored_type = EVENT_TYPE_MAP.get(event_type, "health_note")

    event.event_type = stored_type
    event.occurred_at = occurred_at
    event.notes = notes.strip() or None
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect(edit_url, "Could not save the event.")
    return flash_redirect(f"/reptiles/{reptile.id}", "Event updated.")

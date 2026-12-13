"""Bulk care tasks (M5.5): apply one task to many reptiles in a single submission.

Kepters often do the same thing to every reptile at once — a water change, a
cleaning, a supplement round, or a feeding round. This page lets a keeper or
admin tick several reptiles (optionally filtered by enclosure or species) and
apply the task once:

- Water change / Cleaning / Supplement → one ``events`` row per reptile
  (date-only ``occurred_at``, like the per-reptile event form; supplement
  maps to ``medication``, same as the schedules supplement kind).
- Feeding → one ``feedings`` row per reptile, reusing each reptile's last
  feeder size/count by default, with stock deducted in the same transaction
  (same helpers as the single feeding form). Reptiles that can't be fed
  (no feeder on record, or out of stock) are skipped and listed in the
  result message rather than aborting the whole batch.
"""
from datetime import timezone

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import FLASH_COOKIE, flash_redirect, get_all_keepers, get_flash, require_writer
from .. import scheduler
from ..config import get_settings
from ..database import get_db
from ..scoping import scoped_edit_filter
from ..models import (
    Alert,
    Enclosure,
    Event,
    FeederSize,
    FeederStock,
    Feeding,
    HASettings,
    Reptile,
    StockMovement,
    User,
    utcnow,
)
from ..timeutil import (
    is_future_date,
    is_future_local,
    local_now_input,
    local_today,
    parse_local_datetime,
)
from .feedings import (
    _last_feeding,
    _low_stock_alert,
    _resolve_low_stock_alert,
    _size_options,
)
from .schedules import close_due_feeding_schedules

from ..jinja import templates  # shared env — see app/jinja.py

router = APIRouter()

# Task value -> (label, stored event_type). Feeding is handled separately —
# it creates Feeding rows, not Event rows.
EVENT_TASKS = [
    ("water_change", "Water change", "water_change"),
    ("cleaning", "Cleaning", "cleaning"),
    ("supplement", "Supplement", "medication"),
]
TASK_LABELS = {value: label for value, label, _ in EVENT_TASKS}
TASK_LABELS["feeding"] = "Feeding"


def _render(request: Request, template: str, context: dict):
    """Render a page and clear the one-shot flash cookie (same pattern as /profile)."""
    flash = get_flash(request)
    response = templates.TemplateResponse(request, template, {**context, "flash": flash})
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


def _active_reptiles(
    db: Session, user: User | None = None, all_keepers: bool = False
) -> list[Reptile]:
    """Active reptiles the user owns or has an ``edit`` share on
    (``user=None`` = unscoped)."""
    query = select(Reptile).where(Reptile.status == "active").order_by(Reptile.name)
    if user is not None:
        reptile_scope = scoped_edit_filter(Reptile, user, db, "reptile", all_keepers)
        if reptile_scope is not None:
            query = query.where(reptile_scope)
    return db.scalars(query).all()


@router.get("/bulk")
def bulk_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    all_keepers: bool = Depends(get_all_keepers),
):
    reptiles = _active_reptiles(db, user, all_keepers)
    # Enclosures of the visible reptiles drive the filter dropdown.
    enclosure_ids = {r.enclosure_id for r in reptiles if r.enclosure_id is not None}
    enclosures = (
        db.scalars(
            select(Enclosure).where(Enclosure.id.in_(enclosure_ids)).order_by(Enclosure.name)
        ).all()
        if enclosure_ids
        else []
    )
    # Plain dicts (not ORM objects) so the template can safely `tojson` them
    # for Alpine's enclosure/species/location filters.
    reptile_rows = [
        {
            "id": r.id,
            "name": r.name,
            "species": r.species,
            "enclosure_id": r.enclosure_id,
            "enclosure_name": r.enclosure.name if r.enclosure is not None else None,
            "location": r.location or (r.enclosure.location if r.enclosure is not None else None),
        }
        for r in reptiles
    ]
    species = sorted({r.species for r in reptiles})
    # Free-text locations across the visible reptiles (same source as the
    # reptiles list filter); blanks drop out.
    locations = sorted({row["location"] for row in reptile_rows if row["location"]})
    context = {
        "user": user,
        "settings": get_settings(),
        "reptiles": reptile_rows,
        "enclosures": enclosures,
        "species": species,
        "locations": locations,
        "event_tasks": EVENT_TASKS,
        "sizes": _size_options(db, user, all_keepers),
        "can_all_keepers": user.role == "admin",
        "all_keepers": all_keepers,
        "today": local_today(),
        "now_input": local_now_input(),
    }
    return _render(request, "bulk.html", context)


@router.post("/bulk")
def bulk_apply(
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    reptile_ids: list[str] = Form([]),
    task: str = Form(""),
    occurred_at: str = Form(""),
    fed_at: str = Form(""),
    notes: str = Form(""),
    feeder_size_id: str = Form(""),
    count: str = Form("1"),
):
    if task not in TASK_LABELS:
        return flash_redirect("/bulk", "Pick a task.")

    # Which reptiles were ticked (every checkbox submits under `reptile_ids`).
    selected_ids: list[int] = []
    for chunk in reptile_ids:
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            selected_ids.append(int(chunk))
        except ValueError:
            continue
    reptiles = [
        r
        for rid in selected_ids
        if (r := db.get(Reptile, rid)) is not None and r.status == "active"
    ]
    if not reptiles:
        return flash_redirect("/bulk", "Select at least one reptile.")

    notes = notes.strip() or None
    label = TASK_LABELS[task]

    if task != "feeding":
        return _apply_event_task(db, user, reptiles, task, occurred_at, notes, label)
    return _apply_feeding(db, user, reptiles, fed_at, notes, feeder_size_id, count)


def _apply_event_task(
    db: Session,
    user: User,
    reptiles: list[Reptile],
    task: str,
    occurred_at: str,
    notes: str | None,
    label: str,
) -> RedirectResponse:
    """Water change / cleaning / supplement → one events row per reptile."""
    _, _, stored_type = next(t for t in EVENT_TASKS if t[0] == task)
    occurred_at = occurred_at.strip()
    if not occurred_at:
        return flash_redirect("/bulk", "Pick a date.")
    if is_future_date(occurred_at):
        return flash_redirect("/bulk", "Date can't be in the future.")

    for reptile in reptiles:
        db.add(
            Event(
                reptile_id=reptile.id,
                event_type=stored_type,
                occurred_at=occurred_at,
                notes=notes,
                user_id=user.id,
            )
        )
    db.commit()
    return flash_redirect(
        "/bulk", f"{label} logged for {len(reptiles)} reptile(s) on {occurred_at}."
    )


def _apply_feeding(
    db: Session,
    user: User,
    reptiles: list[Reptile],
    fed_at: str,
    notes: str | None,
    feeder_size_id: str,
    count: str,
) -> RedirectResponse:
    """Feeding → one feedings row per reptile, deducting stock as we go."""
    # Optional when the feeding happened; defaults to now. Stored as a UTC
    # timestamp like every other record (same rules as the feeding form).
    fed_at_utc = utcnow()
    if fed_at.strip():
        parsed = parse_local_datetime(fed_at)
        if parsed is None:
            return flash_redirect("/bulk", "Feeding date/time is not in a valid format.")
        if is_future_local(parsed):
            return flash_redirect("/bulk", "Feeding date/time can't be in the future.")
        fed_at_utc = parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    explicit_size: FeederSize | None = None
    explicit_size_id = int(feeder_size_id) if feeder_size_id.strip() else None
    if explicit_size_id is not None:
        explicit_size = db.get(FeederSize, explicit_size_id)
        if explicit_size is None:
            return flash_redirect("/bulk", "Feeder size not found.")
    try:
        explicit_count = int(count)
    except ValueError:
        return flash_redirect("/bulk", "Count must be a whole number.")
    if explicit_count <= 0:
        return flash_redirect("/bulk", "Count must be at least 1.")

    fed: list[str] = []
    skipped: list[str] = []
    newly_raised: list[Alert] = []
    for reptile in reptiles:
        if explicit_size is not None:
            size, n, feed_type = explicit_size, explicit_count, None
        else:
            # Default: this reptile's last feeder item/size (and count).
            last = _last_feeding(db, reptile.id)
            size = last.feeder_size if last is not None and last.feeder_size_id is not None else None
            if size is None:
                skipped.append(f"{reptile.name} (no feeder size on record — feed from its page)")
                continue
            n = last.count if last is not None else 1
            feed_type = last.feed_type if last is not None else None

        stock = size.stock
        if stock is None:
            stock = FeederStock(feeder_size_id=size.id)
            db.add(stock)
        if stock.quantity < n:
            skipped.append(f"{reptile.name} (only {stock.quantity} of {size.item.name} — {size.name} left)")
            continue

        feeding = Feeding(
            reptile_id=reptile.id,
            feeder_size_id=size.id,
            count=n,
            accepted="accepted",
            feed_type=feed_type,
            notes=notes or "Feeding (applied from the quick actions page).",
            user_id=user.id,
            fed_at=fed_at_utc,
        )
        db.add(feeding)
        db.flush()  # get feeding.id for the ledger link, still uncommitted
        stock.quantity -= n
        stock.updated_at = fed_at_utc
        db.add(
            StockMovement(
                feeder_size_id=size.id,
                delta=-n,
                reason="feeding",
                feeding_id=feeding.id,
                user_id=user.id,
            )
        )
        new_alert = _low_stock_alert(db, stock, size)
        if new_alert is not None:
            newly_raised.append(new_alert)
        _resolve_low_stock_alert(db, stock, size)
        # This feeding satisfies the reptile's currently-due feeding
        # schedules — staged with the rest of the batch, committed below.
        close_due_feeding_schedules(db, reptile.id, feeding.id)
        fed.append(reptile.name)

    db.commit()

    # Push after the commit — _push_ha opens its own session and only logs
    # a warning on failure, so a bad HA state never fails the batch.
    if newly_raised:
        scheduler._push_ha(db.get(HASettings, 1), newly_raised)
        scheduler._push_web(newly_raised)

    message = f"Feeding logged for {len(fed)} of {len(reptiles)} reptile(s)."
    if skipped:
        message += " Skipped: " + "; ".join(skipped) + "."
    return flash_redirect("/bulk", message)

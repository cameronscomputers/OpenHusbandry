"""Bulk care tasks (M5.5): apply one or more tasks to many reptiles.

Kepters often do the same thing to every reptile at once — a water change, a
cleaning, a supplement round, or a feeding round. This page lets a keeper or
admin tick several reptiles (optionally filtered by enclosure or species) and
one or more tasks, review the plan, and apply it in one go:

- Water change / Cleaning / Supplement → one ``events`` row per reptile per
  task (date-only ``occurred_at``, like the per-reptile event form;
  supplement maps to ``medication``, same as the schedules supplement kind).
- Feeding → one ``feedings`` row per reptile, with the plan resolved on the
  review page (last feeder size/count, falling back to the profile default)
  and editable per reptile there — including an "update default" checkbox
  that writes the chosen size/count back to the reptile's profile. Stock is
  deducted in the same transaction (same helpers as the single feeding form).
  Reptiles that can't be fed (no feeder resolved, or out of stock) are
  skipped and listed in the result message rather than aborting the batch.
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
    local_today,
)
from .feedings import (
    _last_feeding,
    _low_stock_alert,
    _resolve_low_stock_alert,
    _size_options,
)
from .feeders import _size_label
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
# Stable order for iterating the selected tasks (feeding first, then the
# event tasks in the order they appear on the form).
TASK_ORDER = ["feeding"] + [value for value, _, _ in EVENT_TASKS]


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


def _parse_tasks(raw) -> list[str]:
    """The selected tasks, validated and in display order, duplicates dropped."""
    chosen = {str(t).strip() for t in raw if str(t).strip() in TASK_LABELS}
    return [t for t in TASK_ORDER if t in chosen]


def _parse_form_tasks(form) -> list[str]:
    """Tasks from a form submission: ``tasks`` repeats (checkbox group) or a
    single ``task`` field (older submits / hidden input on the review page).

    ``form`` is a Starlette ``FormData`` (awaited in the route) — it has
    ``getlist``/``get`` like a multi-dict.
    """
    raw = form.getlist("tasks")
    if raw:
        return _parse_tasks(raw)
    return _parse_tasks([form.get("task", "")])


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
        "can_all_keepers": user.role == "admin",
        "all_keepers": all_keepers,
        "today": local_today(),
    }
    return _render(request, "bulk.html", context)


@router.post("/bulk/review")
def bulk_review(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    all_keepers: bool = Depends(get_all_keepers),
    reptile_ids: list[str] = Form([]),
    tasks: list[str] = Form([]),
    task: str = Form(""),
    occurred_at: str = Form(""),
    notes: str = Form(""),
):
    """Step 2: confirm (and fine-tune) the plan before applying.

    For feedings this resolves each reptile's plan — its last feeder size
    and count, falling back to the profile default — and renders editable
    inputs so the keeper can change size/qty per row or tick "update
    default". Every value is carried back to ``/bulk`` on confirm.
    """
    tasks = _parse_tasks(tasks or [task])
    if not tasks:
        return flash_redirect("/bulk", "Pick at least one task.")
    reptiles = _active_selection(db, _selected_ids(reptile_ids))
    if not reptiles:
        return flash_redirect("/bulk", "Select at least one reptile.")

    occurred_at = occurred_at.strip()
    if "feeding" not in tasks:
        if not occurred_at:
            return flash_redirect("/bulk", "Pick a date.")
        if is_future_date(occurred_at):
            return flash_redirect("/bulk", "Date can't be in the future.")

    feeding_rows = None
    sizes = None
    stock_map = None
    if "feeding" in tasks:
        sizes = _size_options(db, user, all_keepers)
        feeding_rows = _feeding_plan_rows(db, reptiles)
        # Live stock per size for the review page's JS: every selectable
        # size plus any resolved size that isn't selectable (archived /
        # shared read), so changing a row's feeder updates its stock hint.
        wanted = {sid for sid, _ in sizes}
        for row in feeding_rows:
            if row["size_id"] is not None:
                wanted.add(row["size_id"])
            if row["extra_option"]:
                wanted.add(row["extra_option"][0])
        stock_map = (
            {
                s.feeder_size_id: s.quantity
                for s in db.scalars(
                    select(FeederStock).where(FeederStock.feeder_size_id.in_(wanted))
                ).all()
            }
            if wanted
            else {}
        )

    context = {
        "user": user,
        "settings": get_settings(),
        "tasks": tasks,
        "task_labels": TASK_LABELS,
        "reptiles": reptiles,
        "occurred_at": occurred_at,
        "notes": notes.strip(),
        "feeding_rows": feeding_rows,
        "sizes": sizes or [],
        "stock_map": stock_map or {},
        "all_keepers": all_keepers,
    }
    return _render(request, "bulk_review.html", context)


def _selected_ids(reptile_ids: list[str]) -> list[int]:
    """Parse the repeated ``reptile_ids`` form values into ints, dropping junk."""
    selected_ids: list[int] = []
    for chunk in reptile_ids:
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            selected_ids.append(int(chunk))
        except ValueError:
            continue
    return selected_ids


def _active_selection(db: Session, selected_ids: list[int]) -> list[Reptile]:
    """The selected reptiles that still exist and are active."""
    return [
        r
        for rid in selected_ids
        if (r := db.get(Reptile, rid)) is not None and r.status == "active"
    ]


def _feeding_plan_rows(db: Session, reptiles: list[Reptile]) -> list[dict]:
    """Resolve the review-page plan for a feeding batch: per reptile, its
    last feeder size/count or the profile default.

    Each row carries the resolved ``size_id``/``count`` (editable on the
    review page) plus a stock check. ``extra_option`` covers a resolved size
    that's not among the user's selectable sizes (archived or shared read)
    so the select can still show and keep it.
    """
    rows = []
    for reptile in reptiles:
        row = {"reptile": reptile, "name": reptile.name, "size_id": None,
               "count": None, "stock_qty": 0, "skip": None, "extra_option": None}
        last = _last_feeding(db, reptile.id)
        size = last.feeder_size if last is not None and last.feeder_size_id is not None else None
        if size is None and reptile.default_feeder_size_id is not None:
            size = db.get(FeederSize, reptile.default_feeder_size_id)
        if size is not None:
            row["size_id"] = size.id
            row["extra_option"] = (size.id, _size_label(size))
            if last is not None:
                row["count"] = last.count
            else:
                row["count"] = reptile.default_feeder_qty or 1
            stock = size.stock
            row["stock_qty"] = stock.quantity if stock is not None else 0
        rows.append(row)
    return rows


@router.post("/bulk")
async def bulk_apply(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    reptile_ids: list[str] = Form([]),
):
    # Async route so the dynamic per-reptile keys (``feed_size_<id>`` …) can
    # be read from the raw form; the static fields come via Form() above.
    form = await request.form()
    tasks = _parse_form_tasks(form)
    if not tasks:
        return flash_redirect("/bulk", "Pick at least one task.")

    reptiles = _active_selection(db, _selected_ids(reptile_ids))
    if not reptiles:
        return flash_redirect("/bulk", "Select at least one reptile.")

    if "feeding" in tasks:
        # Hard requirement, matching the review page's disabled Apply button:
        # every reptile must have a feeder chosen. (The placeholder itself is
        # a disabled option, so this also catches hand-crafted posts.)
        per_reptile = _per_reptile_form(form)
        unnamed = [
            r.name for r in reptiles if not per_reptile.get(r.id, ("",))[0]
        ]
        if unnamed:
            return flash_redirect(
                "/bulk",
                "Choose a feeder for every reptile before applying: "
                + ", ".join(unnamed) + ".",
            )

    notes = form.get("notes", "").strip() or None
    occurred_at = form.get("occurred_at", "").strip()
    messages = []
    if "feeding" in tasks:
        message = _apply_feeding(
            db, user, reptiles, notes, form
        )
        messages.append(message)
    for task in tasks:
        if task == "feeding":
            continue
        message = _apply_event_task(db, user, reptiles, task, occurred_at, notes)
        messages.append(message)
    return flash_redirect("/bulk", " ".join(messages))


def _apply_event_task(
    db: Session,
    user: User,
    reptiles: list[Reptile],
    task: str,
    occurred_at: str,
    notes: str | None,
) -> str:
    """Water change / cleaning / supplement → one events row per reptile."""
    _, label, stored_type = next(t for t in EVENT_TASKS if t[0] == task)
    occurred_at = occurred_at.strip()
    if not occurred_at:
        return "Pick a date."
    if is_future_date(occurred_at):
        return "Date can't be in the future."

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
    return f"{label} logged for {len(reptiles)} reptile(s) on {occurred_at}."


def _per_reptile_form(form) -> dict[int, tuple[str, str, bool, bool]]:
    """Per-reptile feeding inputs from the review page:
    ``feed_size_<id>``, ``feed_count_<id>``, ``set_default_<id>``,
    ``skip_deduct_<id>``.

    Named per reptile (rather than aligned parallel lists) so the review
    page can't desync the rows. ``form`` is a Starlette ``FormData``.
    Returns ``{reptile_id: (size, count, set_default, skip_deduct)}`` with
    raw strings; the two booleans are True when the checkbox was ticked.
    ``skip_deduct`` logs the feeding without touching feeder stock.
    """
    out: dict[int, tuple[str, str, bool, bool]] = {}
    # Starlette's FormData.multi_items() yields one (key, value) pair per
    # field with a plain-string value — not a list of values per key.
    for key, value in form.multi_items():
        if key.startswith("feed_size_"):
            rid = key[len("feed_size_"):]
            if rid.isdigit():
                # Tuples are immutable — rebuild with the new size.
                size, count, flag, skip = out.get(int(rid), ("", "1", False, False))
                out[int(rid)] = (value.strip(), count, flag, skip)
        elif key.startswith("feed_count_"):
            rid = key[len("feed_count_"):]
            if rid.isdigit():
                size, count, flag, skip = out.get(int(rid), ("", "1", False, False))
                out[int(rid)] = (size, value.strip(), flag, skip)
        elif key.startswith("set_default_"):
            rid = key[len("set_default_"):]
            if rid.isdigit():
                size, count, _, skip = out.get(int(rid), ("", "1", False, False))
                out[int(rid)] = (size, count, True, skip)
        elif key.startswith("skip_deduct_"):
            rid = key[len("skip_deduct_"):]
            if rid.isdigit():
                size, count, flag, _ = out.get(int(rid), ("", "1", False, False))
                out[int(rid)] = (size, count, flag, True)
    return out


def _apply_feeding(
    db: Session,
    user: User,
    reptiles: list[Reptile],
    notes: str | None,
    form,
) -> str:
    """Feeding → one feedings row per reptile, deducting stock as we go.

    Size/count come from the review page's per-reptile inputs (which the
    review page prefilled from last feeding / profile default). A ticked
    ``set_default`` also writes the size/count to the reptile's profile; a
    ticked ``skip_deduct`` logs the feeding without touching stock.
    """
    # Feedings are logged at the current time (the bulk page has no
    # backdating); stored as a UTC timestamp like every other record.
    fed_at_utc = utcnow()

    per_reptile = _per_reptile_form(form)
    fed: list[str] = []
    skipped: list[str] = []
    newly_raised: list[Alert] = []
    for reptile in reptiles:
        size_raw, count_raw, set_default, skip_deduct = per_reptile.get(
            reptile.id, ("", "1", False, False)
        )
        if not size_raw:
            skipped.append(f"{reptile.name} (no feeder size selected — feed from its page)")
            continue
        try:
            size = db.get(FeederSize, int(size_raw))
        except ValueError:
            size = None
        if size is None:
            skipped.append(f"{reptile.name} (feeder size not found)")
            continue
        try:
            n = int(count_raw) if count_raw else 1
        except ValueError:
            skipped.append(f"{reptile.name} (count must be a whole number)")
            continue
        if n <= 0:
            skipped.append(f"{reptile.name} (count must be at least 1)")
            continue

        stock = None
        if not skip_deduct:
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
            feed_type=None,
            notes=notes or "Feeding (applied from the quick actions page).",
            user_id=user.id,
            fed_at=fed_at_utc,
        )
        db.add(feeding)
        db.flush()  # get feeding.id for the ledger link, still uncommitted
        if stock is not None:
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
        if set_default:
            reptile.default_feeder_size_id = size.id
            reptile.default_feeder_qty = n
        if stock is not None:
            new_alert = _low_stock_alert(db, stock, size)
            if new_alert is not None:
                newly_raised.append(new_alert)
            _resolve_low_stock_alert(db, stock, size)
        # This feeding re-anchors the reptile's feeding schedules to the
        # actual feeding date — staged with the rest of the batch, committed
        # below.
        close_due_feeding_schedules(db, reptile.id, feeding)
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
    return message
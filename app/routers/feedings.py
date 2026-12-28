"""Feeding logging with atomic stock deduction.

A feeding and its stock deduction happen in ONE transaction: the ``feedings``
row and a linked ``stock_movements`` row (reason='feeding') are committed
together, so a feeding is never recorded against a stock total that doesn't
reflect it.

``deduct_stock`` defaults: checked for anything accepted, and for frozen-thawed
refusals (the prey is still used up); unchecked for live/other refusals (the
prey goes back in the container). An explicit checkbox value always wins.
"""
from datetime import timezone
import json

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..auth import (
    FLASH_COOKIE,
    flash_redirect,
    get_all_keepers,
    get_current_user,
    get_flash,
    require_writer,
)
from .. import scheduler
from ..config import get_settings
from ..database import get_db
from ..models import (
    Alert,
    FeederItem,
    FeederSize,
    FeederStock,
    Feeding,
    HASettings,
    Reptile,
    StockMovement,
    User,
    utcnow,
)
from ..scoping import can_edit, scoped_edit_filter
from ..services.schedules import sync_default_feeder
from .feeders import _size_label
from .schedules import close_due_feeding_schedules
from ..timeutil import (
    is_future_local,
    local_now_input,
    local_today,
    parse_local_datetime,
    utc_to_local_input,
)

from ..jinja import templates  # shared env — see app/jinja.py

router = APIRouter()

ACCEPTED_OPTIONS = ["accepted", "refused", "regurgitated"]
FEED_TYPES = ["frozen_thawed", "live", "other"]


def _login_redirect() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


def _render(request: Request, template: str, context: dict):
    """Render a page and clear the one-shot flash cookie (same pattern as /profile)."""
    flash = get_flash(request)
    response = templates.TemplateResponse(request, template, {**context, "flash": flash})
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


def _default_deduct(accepted: str, feed_type: str | None) -> bool:
    """Checkbox absent → default: deduct unless a live/other prey was refused."""
    if accepted == "refused" and feed_type != "frozen_thawed":
        return False
    return True


def _low_stock_alert(
    db: Session, stock: FeederStock, size: FeederSize
) -> Alert | None:
    """Raise (or re-open) the low-stock alert for this size.

    Delegates to the scheduler's shared upsert so a feeding that drops stock
    strictly below the threshold produces the same alert row the background
    check would — and returns it when a row was created or re-opened, so the
    caller can push the HA notification. Returns None when an identical
    alert is already open, and when the size is not low (stock at or above
    the threshold, or no threshold set — 0 disables alerting). Buy-as-needed
    sizes (``restock`` off) never alert.
    """
    if not size.restock:
        return None
    if stock.low_stock_at <= 0 or stock.quantity >= stock.low_stock_at:
        return None
    key = f"low_stock:feeder_size:{size.id}"
    message = f"{size.item.name} — {size.name}: {stock.quantity} left (threshold {stock.low_stock_at})"
    return scheduler._upsert_alert(db, "low_stock", "feeder_size", size.id, message, key)


def _resolve_low_stock_alert(db: Session, stock: FeederStock, size: FeederSize) -> None:
    if stock.low_stock_at > 0 and stock.quantity < stock.low_stock_at:
        return
    key = f"low_stock:feeder_size:{size.id}"
    existing = db.scalar(
        select(Alert).where(Alert.dedupe_key == key, Alert.resolved_at.is_(None))
    )
    if existing is not None:
        existing.resolved_at = utcnow()


def _reptile_options(
    db: Session, user: User | None = None, all_keepers: bool = False
) -> list[tuple[int, str]]:
    """Active reptiles the user owns or has an ``edit`` share on
    (``user=None`` = unscoped)."""
    query = select(Reptile).order_by(Reptile.name)
    if user is not None:
        reptile_scope = scoped_edit_filter(Reptile, user, db, "reptile", all_keepers)
        if reptile_scope is not None:
            query = query.where(reptile_scope)
    reptiles = db.scalars(query).all()
    return [(r.id, r.name) for r in reptiles if r.status == "active"]


def _size_options(
    db: Session,
    user: User | None = None,
    all_keepers: bool = False,
    category: str | None = None,
    exclude_category: str | None = None,
) -> list[tuple[int, str]]:
    """Sizes of active feeders the user owns or has an ``edit`` share on
    (``user=None`` = unscoped). ``category`` restricts the list to sizes whose
    feeder item belongs to that category; ``exclude_category`` drops one
    (e.g. ``"Bulb"`` for feeding forms). Both match case-insensitively —
    legacy rows may be lowercase."""
    query = (
        select(FeederSize)
        .join(FeederItem, FeederSize.feeder_item_id == FeederItem.id)
        .where(
            FeederItem.is_active.is_(True),
            FeederItem.is_archived.is_(False),
            FeederSize.is_archived.is_(False),
        )
        .order_by(FeederItem.name, FeederSize.sort_order, FeederSize.name)
    )
    if category is not None:
        query = query.where(func.lower(FeederItem.category) == category.lower())
    if exclude_category is not None:
        query = query.where(func.lower(FeederItem.category) != exclude_category.lower())
    if user is not None:
        feeder_scope = scoped_edit_filter(FeederItem, user, db, "feeder", all_keepers)
        if feeder_scope is not None:
            query = query.where(feeder_scope)
    sizes = db.scalars(query).all()
    return [(s.id, _size_label(s)) for s in sizes]


def _last_feeding(db: Session, reptile_id: int) -> Feeding | None:
    return db.scalar(
        select(Feeding)
        .where(Feeding.reptile_id == reptile_id)
        .order_by(Feeding.fed_at.desc(), Feeding.id.desc())
        .limit(1)
    )


def _untracked_size_ids(db: Session) -> list[int]:
    """IDs of sizes whose feeder doesn't track stock (consumables) — forms
    hide the deduct-from-stock checkbox for these (the server refuses to
    deduct anyway)."""
    return [
        s.id
        for s in db.scalars(
            select(FeederSize)
            .join(FeederItem, FeederSize.feeder_item_id == FeederItem.id)
            .where(
                FeederItem.is_active.is_(True),
                FeederItem.is_archived.is_(False),
                FeederSize.is_archived.is_(False),
                FeederItem.track_inventory.is_(False),
            )
        )
    ]


def _prefill_form(
    request: Request,
    db: Session,
    user: User,
    reptile_id: int | None,
    error: str | None = None,
    all_keepers: bool = False,
):
    """Build the feeding form context, prefilling from the reptile's last feeding."""
    untracked_ids = _untracked_size_ids(db)
    context = {
        "user": user,
        "settings": get_settings(),
        "reptile_id": reptile_id,
        "reptiles": _reptile_options(db, user, all_keepers),
        # Feeding forms offer prey/diet sizes only — bulbs belong to the
        # enclosure's bulb-change forms, never to a reptile's diet.
        "sizes": _size_options(db, user, all_keepers, exclude_category="Bulb"),
        "untracked_size_ids_json": json.dumps(untracked_ids),
        "accepted_options": ACCEPTED_OPTIONS,
        "feed_types": FEED_TYPES,
        "prefill": None,
        "error": error,
        "now_input": local_now_input(),
        "default_size_id": None,
        "default_qty": None,
    }
    if reptile_id is not None:
        prefill = _last_feeding(db, reptile_id)
        if prefill is not None:
            context["prefill"] = prefill
        # Fall back to the profile's default feeder when the last feeding
        # didn't record one (the template only uses these when no prefill
        # size/count exists).
        reptile = db.get(Reptile, reptile_id)
        if reptile is not None and reptile.default_feeder_size_id is not None:
            context["default_size_id"] = reptile.default_feeder_size_id
            context["default_qty"] = reptile.default_feeder_qty
    return _render(request, "feeding_form.html", context)


# ---------- Form (with "Feed Again" prefill) ----------


@router.get("/feedings/new")
def feeding_new(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    reptile_id: int | None = Query(None),
    all_keepers: bool = Depends(get_all_keepers),
):
    if user is None:
        return _login_redirect()
    return _prefill_form(request, db, user, reptile_id, all_keepers=all_keepers)


@router.get("/reptiles/{reptile_id}/feed-again")
def feeding_feed_again(
    request: Request,
    reptile_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    all_keepers: bool = Depends(get_all_keepers),
):
    """Prefill the feeding form from this reptile's most recent feeding."""
    if user is None:
        return _login_redirect()
    reptile = db.get(Reptile, reptile_id)
    if reptile is None:
        return flash_redirect("/reptiles", "Reptile not found.")
    last = _last_feeding(db, reptile_id)
    if last is None:
        return flash_redirect(
            f"/feedings/new?reptile_id={reptile_id}", f"No previous feedings to copy for {reptile.name}."
        )
    return _prefill_form(request, db, user, reptile_id, all_keepers=all_keepers)


# ---------- Log a feeding (atomic stock deduction) ----------


@router.post("/feedings")
def feeding_create(
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    reptile_id: str = Form(""),
    feeder_size_id: str = Form(""),
    count: str = Form("1"),
    accepted: str = Form("accepted"),
    feed_type: str = Form(""),
    assisted: bool = Form(False),
    deduct_stock: str = Form(""),
    notes: str = Form(""),
    fed_at: str = Form(""),
    save_default: bool = Form(False),
):
    reptile_id = int(reptile_id) if reptile_id.strip() else None
    if reptile_id is None:
        return flash_redirect("/feedings/new", "Choose a reptile.")
    reptile = db.get(Reptile, reptile_id)
    if reptile is None:
        return flash_redirect("/feedings/new", "Reptile not found.")

    if accepted not in ACCEPTED_OPTIONS:
        accepted = "accepted"
    if feed_type and feed_type not in FEED_TYPES:
        feed_type = None
    try:
        count_int = int(count)
    except ValueError:
        return flash_redirect("/feedings/new", "Count must be a whole number.")
    if count_int <= 0:
        return flash_redirect("/feedings/new", "Count must be at least 1.")

    # Optional date for when the feeding happened; defaults to now. Date-only
    # values (the /activity form) follow the bulk convention: today means "at
    # the current time", an earlier date means that day's local midnight.
    # Datetime values (the /feedings/new form) are stored as-is. All stored
    # as a UTC timestamp like every other record.
    fed_at_utc = utcnow()
    fed_at_raw = fed_at.strip()
    if fed_at_raw:
        parsed = parse_local_datetime(fed_at)
        if parsed is None:
            return flash_redirect("/feedings/new", "Feeding date/time is not in a valid format.")
        if is_future_local(parsed):
            return flash_redirect("/feedings/new", "Feeding date/time can't be in the future.")
        if len(fed_at_raw) == 10 and fed_at_raw == local_today():
            # Date-only "today" (e.g. the untouched /activity form): log at
            # the current time rather than local midnight.
            fed_at_utc = utcnow()
        else:
            fed_at_utc = parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    size: FeederSize | None = None
    size_id = int(feeder_size_id) if feeder_size_id.strip() else None
    if size_id is not None:
        size = db.get(FeederSize, size_id)
        if (
            size is None
            or size.item is None
            or not size.item.is_active
            or size.item.is_archived
            or size.is_archived
        ):
            return flash_redirect("/feedings/new", "Feeder size not found.")

    # "Use as default" checkbox: keep the profile's default feeder in sync
    # with what was just logged (size + count) so the next form prefill
    # matches reality. The reptile's active feeding schedules mirror the
    # profile default too (staged; committed with the feeding below).
    if save_default and size is not None:
        reptile.default_feeder_size_id = size.id
        reptile.default_feeder_qty = count_int
        sync_default_feeder(db, reptile)

    # Explicit value always wins; field absent → default for this combination
    # (deduct for anything accepted and for frozen-thawed refusals — the prey
    # is used up either way — but not for live/other refusals, prey goes back).
    flag = deduct_stock.strip().lower()
    if flag in ("on", "1", "true", "yes"):
        should_deduct = True
    elif flag in ("off", "0", "false", "no"):
        should_deduct = False
    else:
        should_deduct = size_id is not None and _default_deduct(accepted, feed_type)
    if should_deduct and size is None:
        should_deduct = False
    # Untracked consumables (powdered diets, supplements) have no stock count
    # to deduct — ignore the flag so no ledger row or negative stock appears.
    if should_deduct and size is not None and not size.item.track_inventory:
        should_deduct = False

    feeding = Feeding(
        reptile_id=reptile.id,
        feeder_size_id=size.id if size else None,
        count=count_int,
        accepted=accepted,
        feed_type=feed_type or None,
        assisted=assisted,
        notes=notes.strip() or None,
        user_id=user.id,
        fed_at=fed_at_utc,
    )
    db.add(feeding)
    db.flush()  # get feeding.id for the ledger link, still uncommitted

    low_stock_alert: Alert | None = None
    if should_deduct and size is not None:
        stock = size.stock
        if stock is None:
            stock = FeederStock(feeder_size_id=size.id)
            db.add(stock)
        if stock.quantity < count_int:
            db.rollback()
            return flash_redirect(
                "/feedings/new",
                f"Only {stock.quantity} of {size.item.name} — {size.name} in stock, "
                f"can't deduct {count_int}. Restock or correct first, or uncheck "
                f"'deduct from stock' and log without deducting.",
            )
        stock.quantity -= count_int
        stock.updated_at = utcnow()
        db.add(
            StockMovement(
                feeder_size_id=size.id,
                delta=-count_int,
                reason="feeding",
                feeding_id=feeding.id,
                user_id=user.id,
            )
        )
        low_stock_alert = _low_stock_alert(db, stock, size)
        _resolve_low_stock_alert(db, stock, size)

    # An accepted feeding re-anchors this reptile's feeding schedules to the
    # actual feeding date (closing any due cycle, run history + alert
    # resolution; refusals never advance) — staged in the same transaction,
    # so everything above/below commits or rolls back as one unit.
    close_due_feeding_schedules(db, reptile.id, feeding)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect("/feedings/new", "Could not record the feeding — check the details.")

    # Push after the commit — _push_ha opens its own session and only logs
    # a warning on failure, so a bad HA state never fails the feeding.
    if low_stock_alert is not None:
        scheduler._push_ha(db.get(HASettings, 1), [low_stock_alert])
        scheduler._push_web([low_stock_alert])

    message = f"Logged {count_int}x {'frozen-thawed' if feed_type == 'frozen_thawed' else feed_type or 'prey'} " \
        f"for {reptile.name} ({accepted})."
    if should_deduct and size is not None:
        message += f" Stock now {stock.quantity}."
    return flash_redirect(f"/reptiles/{reptile.id}", message)


# ---------- Non-destructive edit / delete (historical corrections) ----------


def _check_feeding_permission(db: Session, user: User, feeding: Feeding) -> Reptile | None:
    """Return the feeding's reptile when the user may edit it, else None.

    Viewers are bounced by ``require_writer``; this covers the keeper/admin
    case — the reptile must be owned or shared with ``edit`` (or the user is
    an admin).
    """
    reptile = db.get(Reptile, feeding.reptile_id)
    if reptile is None or not can_edit(db, user, reptile):
        return None
    return reptile


def _render_edit(
    request: Request,
    db: Session,
    user: User,
    feeding: Feeding,
    reptile: Reptile,
    error: str | None = None,
):
    """Render the edit form prefilled from the feeding's current values."""
    size = feeding.feeder_size
    size_options = [
        (s.id, _size_label(s))
        for s in db.scalars(
            select(FeederSize)
            .join(FeederItem, FeederSize.feeder_item_id == FeederItem.id)
            .where(
                FeederItem.is_active.is_(True),
                FeederItem.is_archived.is_(False),
                FeederSize.is_archived.is_(False),
                # Bulbs are never a valid feeding size (same scoping as the
                # create form's list).
                func.lower(FeederItem.category) != "bulb",
            )
            .order_by(FeederItem.name, FeederSize.sort_order, FeederSize.name)
        )
    ]
    # Keep the feeding's current size selectable even if its feeder (or the
    # size itself) has been archived, so saving the form doesn't silently
    # drop the link.
    if (
        size is not None
        and size.item is not None
        and (size.item.is_archived or size.is_archived)
        and all(sid != size.id for sid, _ in size_options)
    ):
        size_options.append((size.id, f"{_size_label(size)} (archived)"))
    context = {
        "user": user,
        "settings": get_settings(),
        "feeding": feeding,
        "reptile": reptile,
        "sizes": size_options,
        "accepted_options": ACCEPTED_OPTIONS,
        "error": error,
        "fed_at_input": utc_to_local_input(feeding.fed_at),
        "now_input": local_now_input(),
    }
    return _render(request, "feeding_edit.html", context)


@router.get("/feedings/{feeding_id}/edit")
def feeding_edit(
    request: Request,
    feeding_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """Edit a logged feeding. Deliberately non-destructive: only the feeding
    row itself is touched — no stock deduction, reversal or ledger entry."""
    feeding = db.get(Feeding, feeding_id)
    if feeding is None:
        return flash_redirect("/reptiles", "Feeding not found.")
    reptile = _check_feeding_permission(db, user, feeding)
    if reptile is None:
        return flash_redirect(
            f"/reptiles/{feeding.reptile_id}", "You don't have permission to edit this feeding."
        )
    return _render_edit(request, db, user, feeding, reptile)


@router.post("/feedings/{feeding_id}/edit")
def feeding_update(
    feeding_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    feeder_size_id: str = Form(""),
    count: str = Form("1"),
    accepted: str = Form("accepted"),
    notes: str = Form(""),
    fed_at: str = Form(""),
):
    """Save corrected details for a historical feeding.

    Updates ``fed_at`` / feeder size / count / response / notes only. Stock
    quantities and the stock-movement ledger are untouched, so correcting
    history can never shift current inventory.
    """
    feeding = db.get(Feeding, feeding_id)
    if feeding is None:
        return flash_redirect("/reptiles", "Feeding not found.")
    reptile = _check_feeding_permission(db, user, feeding)
    if reptile is None:
        return flash_redirect(
            f"/reptiles/{feeding.reptile_id}", "You don't have permission to edit this feeding."
        )

    if accepted not in ACCEPTED_OPTIONS:
        accepted = "accepted"
    try:
        count_int = int(count)
    except ValueError:
        count_int = 0
    if count_int <= 0:
        return flash_redirect(f"/feedings/{feeding_id}/edit", "Count must be a whole number of at least 1.")

    size: FeederSize | None = None
    size_id = int(feeder_size_id) if feeder_size_id.strip() else None
    if size_id is not None:
        size = db.get(FeederSize, size_id)
        if size is None:
            return flash_redirect(f"/feedings/{feeding_id}/edit", "Feeder size not found.")

    fed_at_utc = utcnow()
    if fed_at.strip():
        parsed = parse_local_datetime(fed_at)
        if parsed is None:
            return flash_redirect(f"/feedings/{feeding_id}/edit", "Feeding date/time is not in a valid format.")
        if is_future_local(parsed):
            return flash_redirect(f"/feedings/{feeding_id}/edit", "Feeding date/time can't be in the future.")
        fed_at_utc = parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    feeding.feeder_size_id = size.id if size else None
    feeding.count = count_int
    feeding.accepted = accepted
    feeding.notes = notes.strip() or None
    feeding.fed_at = fed_at_utc

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect(f"/feedings/{feeding_id}/edit", "Could not save the feeding — check the details.")
    return flash_redirect(f"/reptiles/{reptile.id}", f"Updated feeding for {reptile.name} (stock unchanged).")


@router.post("/feedings/{feeding_id}/delete")
def feeding_delete(
    feeding_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """Remove a feeding row from history without reversing any stock.

    No ``feeder_stock`` or ``stock_movements`` rows are touched — the ledger
    keeps whatever deduction was originally made.
    """
    feeding = db.get(Feeding, feeding_id)
    if feeding is None:
        return flash_redirect("/reptiles", "Feeding not found.")
    reptile = _check_feeding_permission(db, user, feeding)
    if reptile is None:
        return flash_redirect(
            f"/reptiles/{feeding.reptile_id}", "You don't have permission to delete this feeding."
        )
    db.delete(feeding)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect(f"/reptiles/{reptile.id}", "Could not delete the feeding.")
    return flash_redirect(f"/reptiles/{reptile.id}", f"Deleted feeding for {reptile.name} (stock unchanged).")

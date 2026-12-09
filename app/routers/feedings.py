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

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..auth import (
    FLASH_COOKIE,
    flash_redirect,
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
from ..scoping import scoped_edit_filter
from ..timeutil import is_future_local, local_now_input, parse_local_datetime

from ..jinja import templates  # shared env — see app/jinja.py

router = APIRouter()

ACCEPTED_OPTIONS = ["accepted", "refused"]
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
    to/below the threshold produces the same alert row the background check
    would — and returns it when a row was created or re-opened, so the
    caller can push the HA notification. Returns None when an identical
    alert is already open.
    """
    if stock.quantity > stock.low_stock_at:
        return None
    key = f"low_stock:feeder_size:{size.id}"
    message = f"{size.item.name} — {size.name}: {stock.quantity} left (threshold {stock.low_stock_at})"
    return scheduler._upsert_alert(db, "low_stock", "feeder_size", size.id, message, key)


def _resolve_low_stock_alert(db: Session, stock: FeederStock, size: FeederSize) -> None:
    if stock.quantity <= stock.low_stock_at:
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
    db: Session, user: User | None = None, all_keepers: bool = False
) -> list[tuple[int, str]]:
    """Sizes of active feeders the user owns or has an ``edit`` share on
    (``user=None`` = unscoped)."""
    query = (
        select(FeederSize)
        .join(FeederItem, FeederSize.feeder_item_id == FeederItem.id)
        .where(FeederItem.is_active.is_(True))
        .order_by(FeederItem.name, FeederSize.sort_order, FeederSize.name)
    )
    if user is not None:
        feeder_scope = scoped_edit_filter(FeederItem, user, db, "feeder", all_keepers)
        if feeder_scope is not None:
            query = query.where(feeder_scope)
    sizes = db.scalars(query).all()
    return [(s.id, f"{s.item.name} — {s.name}") for s in sizes]


def _last_feeding(db: Session, reptile_id: int) -> Feeding | None:
    return db.scalar(
        select(Feeding)
        .where(Feeding.reptile_id == reptile_id)
        .order_by(Feeding.fed_at.desc(), Feeding.id.desc())
        .limit(1)
    )


def _prefill_form(
    request: Request,
    db: Session,
    user: User,
    reptile_id: int | None,
    error: str | None = None,
    all_keepers: bool = False,
):
    """Build the feeding form context, prefilling from the reptile's last feeding."""
    context = {
        "user": user,
        "settings": get_settings(),
        "reptile_id": reptile_id,
        "reptiles": _reptile_options(db, user, all_keepers),
        "sizes": _size_options(db, user, all_keepers),
        "accepted_options": ACCEPTED_OPTIONS,
        "feed_types": FEED_TYPES,
        "prefill": None,
        "error": error,
        "now_input": local_now_input(),
    }
    if reptile_id is not None:
        prefill = _last_feeding(db, reptile_id)
        if prefill is not None:
            context["prefill"] = prefill
    return _render(request, "feeding_form.html", context)


# ---------- Form (with "Feed Again" prefill) ----------


@router.get("/feedings/new")
def feeding_new(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    reptile_id: int | None = Query(None),
    all_keepers: bool = False,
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
    all_keepers: bool = False,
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

    # Optional date/time for when the feeding happened; defaults to now.
    # Stored as a UTC timestamp like every other record.
    fed_at_utc = utcnow()
    if fed_at.strip():
        parsed = parse_local_datetime(fed_at)
        if parsed is None:
            return flash_redirect("/feedings/new", "Feeding date/time is not in a valid format.")
        if is_future_local(parsed):
            return flash_redirect("/feedings/new", "Feeding date/time can't be in the future.")
        fed_at_utc = parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    size: FeederSize | None = None
    size_id = int(feeder_size_id) if feeder_size_id.strip() else None
    if size_id is not None:
        size = db.get(FeederSize, size_id)
        if size is None:
            return flash_redirect("/feedings/new", "Feeder size not found.")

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

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect("/feedings/new", "Could not record the feeding — check the details.")

    # Push after the commit — _push_ha opens its own session and only logs
    # a warning on failure, so a bad HA state never fails the feeding.
    if low_stock_alert is not None:
        scheduler._push_ha(db.get(HASettings, 1), [low_stock_alert])

    message = f"Logged {count_int}x {'frozen-thawed' if feed_type == 'frozen_thawed' else feed_type or 'prey'} " \
        f"for {reptile.name} ({accepted})."
    if should_deduct and size is not None:
        message += f" Stock now {stock.quantity}."
    return flash_redirect(f"/reptiles/{reptile.id}", message)

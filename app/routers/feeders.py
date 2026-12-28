"""Feeder inventory: item/size CRUD plus stock adjustments.

Every stock change (restock, waste, correction) updates the running total in
``feeder_stock`` and appends a ``stock_movements`` ledger row in the same
transaction, so the ledger is the audit trail and the total is always
reconstructable from it. Dropping to/below ``low_stock_at`` raises a
deduplicated ``low_stock`` alert; back above the threshold resolves it.
"""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import delete, select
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
    ResourceShare,
    Reptile,
    Schedule,
    ShoppingListItem,
    ShoppingQtyOverride,
    StockMovement,
    User,
    utcnow,
)
from ..scoping import (
    can_edit,
    can_manage,
    can_view,
    owner_display_name,
    schedule_visible_ids,
    scoped_filter,
    share_targets,
)
from ..timeutil import format_local_dt, local_today, local_tz

from ..jinja import templates  # shared env — see app/jinja.py
from ..services.schedules import sync_default_feeder

router = APIRouter()

# Standard presets offered in the create/edit forms — free text is still
# allowed (the form uses a ``datalist``), and legacy values like "rodent"
# stay valid since the CHECK constraint was dropped in 0017.
CATEGORIES = [
    "Mouse",
    "Rat",
    "Roach",
    "Cricket",
    "Worm",
    "Quail",
    "Chick",
    "Powdered Diet",
    "Supplement",
    "Bulb",
    "Other",
]
ADJUST_KINDS = ["restock", "waste", "correction"]
ADJUST_LABELS = {"restock": "restocked", "waste": "discarded", "correction": "correction"}


def _normalize_category(raw: str) -> str:
    """Trim custom category text and store it in Title Case; fall back to
    "Other" when blank. Presets are only suggestions — any non-blank value
    is kept (e.g. "rodent" → "Rodent")."""
    value = (raw or "").strip()
    return value.title() if value else "Other"


def _login_redirect() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


def _render(request: Request, template: str, context: dict):
    """Render a page and clear the one-shot flash cookie (same pattern as /profile)."""
    flash = get_flash(request)
    response = templates.TemplateResponse(request, template, {**context, "flash": flash})
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


def _get_size_or_none(db: Session, size_id: int) -> FeederSize | None:
    size = db.get(FeederSize, size_id)
    if size is None or size.item is None or not size.item.is_active or size.item.is_archived:
        return None
    return size


def _size_label(size: FeederSize) -> str:
    """Dropdown label for a feeder size. Untracked consumables carry a single
    implicit "Standard" size, so the redundant suffix is elided there."""
    if size.name == "Standard" and not size.item.track_inventory:
        return size.item.name
    return f"{size.item.name} — {size.name}"


def _ensure_default_size(db: Session, item: FeederItem) -> FeederSize | None:
    """Create the implicit "Standard" size for an untracked consumable.

    Untracked feeders (powdered diets, supplements) have no stock counts, but
    they still need one selectable size so feeding logs and schedules can
    link to them. Called when a feeder is created untracked or toggled to
    untracked; a no-op when the item already has sizes.
    """
    if item.track_inventory or item.sizes:
        return None
    size = FeederSize(feeder_item_id=item.id, name="Standard", sort_order=1)
    db.add(size)
    db.flush()  # populate size.id before the stock row's FK needs it
    db.add(FeederStock(feeder_size_id=size.id, quantity=0, low_stock_at=5, max_stock=None))
    return size


def _share_context(db: Session, user: User, item: FeederItem) -> dict:
    """Context for the share controls on the feeder list page.

    Owners, admins and ``edit``-shared users may manage shares; everyone
    who can view the feeder sees the current share list.
    """
    can = can_edit(db, user, item)
    shares = (
        db.scalars(
            select(ResourceShare).where(
                ResourceShare.resource_type == "feeder",
                ResourceShare.resource_id == item.id,
            )
        ).all()
        if can_view(db, user, item)
        else []
    )
    manage = can and can_manage(user)
    return {
        "shares": shares,
        "other_users": (
            share_targets(db, user, db.get(User, item.owner_id), shares) if manage else []
        ),
        "can_manage_shares": manage,
        "owner_name": owner_display_name(db, user, item),
    }


def _low_stock_alert(db: Session, stock: FeederStock, size: FeederSize) -> Alert | None:
    """Raise (or re-open) the low-stock alert for this size.

    Delegates to the scheduler's shared upsert so a stock adjustment that
    drops the total strictly below the threshold produces the same alert row
    the feeding path and the background check would — and returns it when a
    row was created or re-opened, so the caller can push the HA notification.
    Returns None when an identical alert is already open, and when the size
    is not low (stock at or above the threshold, or no threshold set — 0
    disables alerting). Buy-as-needed sizes (``restock`` off) never alert.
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
    existing = db.scalar(select(Alert).where(Alert.dedupe_key == key, Alert.resolved_at.is_(None)))
    if existing is not None:
        existing.resolved_at = utcnow()


def _sync_low_stock_alert(db: Session, size: FeederSize) -> Alert | None:
    """Re-sync the low-stock alert after the threshold changed.

    The alert message embeds the threshold and whether one is raised depends
    on it, so after a threshold edit: stock strictly below the new threshold
    (and a threshold above zero) → (re-)open the alert with the fresh
    message, refreshing the text in place when one is already open; stock at
    or above it, or no threshold → resolve any open alert.
    Returns the alert when a row was created or re-opened, so the caller can
    push the HA notification.
    """
    stock = size.stock
    if stock is None:
        return None
    key = f"low_stock:feeder_size:{size.id}"
    if not size.restock:
        # Buy-as-needed: resolve any alert left over from when restock was on.
        existing = db.scalar(
            select(Alert).where(Alert.dedupe_key == key, Alert.resolved_at.is_(None))
        )
        if existing is not None:
            existing.resolved_at = utcnow()
        return None
    if stock.low_stock_at <= 0 or stock.quantity >= stock.low_stock_at:
        _resolve_low_stock_alert(db, stock, size)
        return None
    message = f"{size.item.name} — {size.name}: {stock.quantity} left (threshold {stock.low_stock_at})"
    return scheduler._upsert_alert(
        db, "low_stock", "feeder_size", size.id, message, key, refresh_message=True
    )


def _clear_size_alerts(db: Session, size_ids: list[int]) -> None:
    """Resolve open low-stock alerts for sizes about to be deleted.

    Alert rows are not cascaded from feeder sizes, so deleting a size (or
    its item) would otherwise leave open alerts pointing at a size that no
    longer exists. Resolve them in the same transaction as the delete.
    """
    if not size_ids:
        return
    keys = [f"low_stock:feeder_size:{size_id}" for size_id in size_ids]
    open_alerts = db.scalars(
        select(Alert).where(Alert.dedupe_key.in_(keys), Alert.resolved_at.is_(None))
    ).all()
    for alert in open_alerts:
        alert.resolved_at = utcnow()


def _parse_price(raw: str | None) -> float | None:
    """Parse an optional dollar amount into a float, or None when blank.

    Raises ``ValueError`` on garbage or negative input so callers can flash a
    friendly message. Accepts plain numbers with an optional leading ``$``.
    """
    text = (raw or "").strip().lstrip("$").replace(",", "").strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        raise ValueError("Prices must be numbers.")
    if value < 0:
        raise ValueError("Prices cannot be negative.")
    return value


def _parse_pack_size(raw: str | None) -> int | None:
    """Parse an optional pack size into a positive int, or None when blank.

    Raises ``ValueError`` on garbage or non-positive input.
    """
    text = (raw or "").strip()
    if not text:
        return None
    try:
        value = int(text)
    except ValueError:
        raise ValueError("Pack size must be a whole number.")
    if value <= 0:
        raise ValueError("Pack size must be greater than zero.")
    return value


def _apply_pricing(size: FeederSize, pack_size: int | None, pack_cost: float | None, unit_cost: float | None) -> None:
    """Validate the pricing combination and write it onto the size.

    A pack price needs both halves (``pack_cost`` with a ``pack_size``); a
    bare ``unit_cost`` stands alone. Blank fields clear — the three columns
    are purely optional and the derived ``unit_price`` picks whichever is set.
    """
    if pack_cost is not None and pack_size is None:
        raise ValueError("Pack cost needs a pack size — e.g. $25.00 per 500.")
    size.pack_size = pack_size
    size.pack_cost = pack_cost
    size.unit_cost = unit_cost


def _order_qty(stock: FeederStock, override: ShoppingQtyOverride | None) -> int:
    """Order quantity for a low-stock size: the user's pinned override if
    set, else top-up to the max-stock target (``max_stock - stock``), else
    the low-stock threshold (legacy behavior)."""
    if override is not None:
        return override.qty
    if stock.max_stock is not None:
        top_up = stock.max_stock - stock.quantity
        if top_up > 0:
            return top_up
    return max(stock.low_stock_at, 0)


def _apply_adjustment(
    db: Session, size: FeederSize, stock: FeederStock, kind: str, quantity: int, note: str, user: User
) -> Alert | None:
    """Apply one stock movement: update the total + append the ledger row atomically.

    Returns the low-stock alert when this adjustment created or re-opened
    one, so the caller can push it to Home Assistant after committing;
    None otherwise (an identical alert is already open, or the stock stayed
    above the threshold).
    """
    if kind == "restock":
        if quantity <= 0:
            raise ValueError("Restock amount must be a positive number.")
        delta = quantity
    elif kind == "waste":
        if quantity <= 0:
            raise ValueError("Discard amount must be a positive number.")
        if quantity > stock.quantity:
            raise ValueError(
                f"Cannot discard {quantity} — only {stock.quantity} in stock."
            )
        delta = -quantity
    else:  # correction
        if quantity == 0:
            raise ValueError("Correction amount cannot be zero.")
        if stock.quantity + quantity < 0:
            raise ValueError(
                f"Correction of {quantity} would take stock below 0 "
                f"(currently {stock.quantity})."
            )
        delta = quantity

    stock.quantity += delta
    stock.updated_at = utcnow()
    if kind == "restock":
        size.last_restocked_at = utcnow()
    db.add(
        StockMovement(
            feeder_size_id=size.id,
            delta=delta,
            reason=kind,
            user_id=user.id,
            note=note or None,
        )
    )
    alert = _low_stock_alert(db, stock, size)
    _resolve_low_stock_alert(db, stock, size)
    return alert


# ---------- Item list (also the stock overview) ----------


@router.get("/consumables")
def feeder_list(
    request: Request,
    location: str = "",
    category: str = "",
    q: str = "",
    show_archived: bool = False,
    all_keepers: bool = Depends(get_all_keepers),
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if user is None:
        return _login_redirect()
    stmt = select(FeederItem)
    scope = scoped_filter(FeederItem, user, db, "feeder", all_keepers)
    if scope is not None:
        stmt = stmt.where(scope)
    items = db.scalars(stmt.order_by(FeederItem.name)).all()
    all_locations = sorted({i.storage_location for i in items if i.storage_location})
    # Categories present on feeders this user can see (incl. archived, so the
    # filter bar doesn't reshuffle when toggling the archive view).
    active_categories = sorted({i.category for i in items if i.category}, key=str.lower)
    has_archived = any(i.is_archived or any(s.is_archived for s in i.sizes) for i in items)
    if not show_archived:
        items = [i for i in items if not i.is_archived]
    if location:
        items = [i for i in items if i.storage_location == location]
    if category:
        # Case-insensitive: legacy rows may still hold lowercase values while
        # new saves normalize to Title Case.
        items = [i for i in items if (i.category or "").lower() == category.lower()]
    # Group headings come from the categories actually on this page — custom
    # text categories wouldn't be in CATEGORIES.
    page_categories = sorted({i.category for i in items}, key=str.lower)
    # Archived sizes are hidden unless the archive view is on, so the size
    # count, rows and low-stock badges all respect the toggle.
    visible_sizes = {
        item.id: sorted(
            (s for s in item.sizes if show_archived or not s.is_archived),
            key=lambda s: (s.sort_order, s.name),
        )
        for item in items
    }
    # Search across parent name, size name, category and supplier. A hit on
    # the parent (name/category) keeps every visible size; a hit only inside
    # the size rows keeps just the matching sizes, so the card doesn't bury
    # the match among the rest of the item's sizes.
    q = q.strip()
    if q:
        needle = q.lower()

        def _size_matches(s: FeederSize) -> bool:
            return needle in (s.name or "").lower() or needle in (s.supplier or "").lower()

        kept_items: list[FeederItem] = []
        kept_sizes: dict[int, list[FeederSize]] = {}
        for item in items:
            sizes = visible_sizes.get(item.id, [])
            if needle in (item.name or "").lower() or needle in (item.category or "").lower():
                kept_items.append(item)
                kept_sizes[item.id] = sizes
            else:
                matching = [s for s in sizes if _size_matches(s)]
                if matching:
                    kept_items.append(item)
                    kept_sizes[item.id] = matching
        items = kept_items
        visible_sizes = kept_sizes
        page_categories = sorted({i.category for i in items}, key=str.lower)
    # Recomputed after the search filter so the movements ledger below only
    # shows rows for the sizes actually on the page.
    size_ids = [size.id for sizes in visible_sizes.values() for size in sizes]
    # Pre-format last-restocked timestamps (UTC → viewer tz) router-side so the
    # template can render them as-is.
    restock_dates = {
        size.id: format_local_dt(size.last_restocked_at)
        for item in items
        for size in item.sizes
    }
    # No hard cap: the list page collapses everything past the first ten
    # client-side, so "Show more / Show all" never needs a server round-trip.
    recent_movements = (
        db.scalars(
            select(StockMovement)
            .where(StockMovement.feeder_size_id.in_(size_ids))
            .order_by(StockMovement.created_at.desc())
        ).all()
        if size_ids
        else []
    )
    return _render(
        request,
        "feeders.html",
        {
            "user": user,
            "settings": get_settings(),
            "items": items,
            "visible_sizes": visible_sizes,
            "categories": CATEGORIES,
            "page_categories": page_categories,
            "active_categories": active_categories,
            "category": category,
            "q": q,
            "show_archived": show_archived,
            "has_archived": has_archived,
            "adjust_kinds": ADJUST_KINDS,
            "adjust_labels": ADJUST_LABELS,
            "recent_movements": recent_movements,
            "share_contexts": {item.id: _share_context(db, user, item) for item in items},
            "all_locations": all_locations,
            "location": location,
            "restock_dates": restock_dates,

            "transfer_users": (
                db.scalars(
                    select(User)
                    .where(
                        User.role.in_(("keeper", "admin")),
                        User.id != user.id,
                    )
                    .order_by(User.display_name)
                ).all()
                if user.role in ("keeper", "admin")
                else []
            ),
        },
    )


# ---------- Item CRUD ----------


@router.post("/consumables")
def feeder_create(
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    name: str = Form(""),
    category: str = Form("Other"),
    storage_location: str = Form(""),
    track_inventory: bool = Form(True),
):
    name = name.strip()
    if not name:
        return flash_redirect("/consumables", "Feeder name is required.")
    item = FeederItem(
        name=name,
        category=_normalize_category(category),
        storage_location=storage_location.strip() or None,
        track_inventory=track_inventory,
        owner_id=user.id,
    )
    db.add(item)
    try:
        db.flush()  # populate item.id so the implicit size can reference it
        if not track_inventory:
            _ensure_default_size(db, item)
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect("/consumables", f"A feeder named {name} already exists.")
    return flash_redirect("/consumables", f"Created feeder {name}.")


@router.post("/consumables/{item_id}")
@router.post("/consumables/{item_id}/edit")
def feeder_update(
    item_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    name: str = Form(""),
    category: str = Form("Other"),
    is_active: bool | None = Form(None),
    storage_location: str = Form(""),
    track_inventory: bool = Form(True),
    supplier: str = Form(""),
):
    """Edit a feeder's item-level fields plus its first size's supplier.
    Stock quantities and historical ``stock_movements`` are never touched
    here. ``supplier`` applies to the item's first size (by sort order);
    low-stock thresholds and the restock toggle are per-size now and are
    edited on each size's own form. ``is_active`` is only changed when the
    form sends it — the edit form no longer exposes it (archiving covers
    deactivation), but older clients/imports may still post it."""
    item = db.get(FeederItem, item_id)
    if item is None or not can_edit(db, user, item):
        return flash_redirect("/consumables", "Feeder not found.")
    name = name.strip()
    if not name:
        return flash_redirect("/consumables", "Feeder name is required.")
    item.name = name
    item.category = _normalize_category(category)
    if is_active is not None:
        item.is_active = is_active
    item.storage_location = storage_location.strip() or None
    item.track_inventory = track_inventory
    # Toggling to untracked gives the item its implicit "Standard" size so it
    # stays selectable in feeding logs and schedules.
    if not track_inventory:
        _ensure_default_size(db, item)
    sizes = sorted(item.sizes, key=lambda s: (s.sort_order, s.name))
    target_size = sizes[0] if sizes else None
    if target_size is not None and supplier.strip():
        target_size.supplier = supplier.strip()
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect("/consumables", f"A feeder named {name} already exists.")
    return flash_redirect("/consumables", f"Updated feeder {name}.")


@router.post("/consumables/{item_id}/delete")
def feeder_delete(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """Hard delete: removes the item, its sizes, stock, ledger rows, and its
    ``resource_shares``. Historical feeding logs are kept — their
    ``feeder_size_id`` is detached (set to NULL) first so the history
    survives without a linked feeder item.

    Gated to owners and admins: other keepers can't delete someone else's
    feeder, and viewers are read-only.
    """
    item = db.get(FeederItem, item_id)
    if item is None or (item.owner_id != user.id and user.role != "admin"):
        return flash_redirect("/consumables", "Feeder not found.")
    name = item.name
    size_ids = [size.id for size in item.sizes]
    # Detach historical feeding logs so they survive the cascade.
    for feeding in db.scalars(
        select(Feeding).where(Feeding.feeder_size_id.in_(size_ids))
    ):
        feeding.feeder_size_id = None
    # Clear reptile-profile defaults pointing at any of the item's sizes
    # (the column has no DB-level FK to do this for us). Their active feeding
    # schedules mirror the cleared default (staged; committed with the delete).
    if size_ids:
        for reptile in db.scalars(
            select(Reptile).where(Reptile.default_feeder_size_id.in_(size_ids))
        ):
            reptile.default_feeder_size_id = None
            sync_default_feeder(db, reptile)
    # Resolve any open low-stock alerts the sizes own (alerts are not cascaded).
    _clear_size_alerts(db, size_ids)
    # Remove share rows explicitly (the FK has no cascade).
    for share in db.scalars(
        select(ResourceShare).where(
            ResourceShare.resource_type == "feeder",
            ResourceShare.resource_id == item.id,
        )
    ):
        db.delete(share)
    db.delete(item)  # cascades to sizes, stock rows, and ledger rows
    db.commit()
    return flash_redirect("/consumables", f"Deleted feeder {name}.")


@router.post("/consumables/{item_id}/archive")
def feeder_archive(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """Toggle a feeder's archived state.

    Archived feeders are hidden from the default list, the feeding/schedule
    dropdowns, and the shopping list; their open low-stock alerts are
    resolved so they don't linger. Owners and admins only.
    """
    item = db.get(FeederItem, item_id)
    if item is None or (item.owner_id != user.id and user.role != "admin"):
        return flash_redirect("/consumables", "Feeder not found.")
    item.is_archived = not item.is_archived
    if item.is_archived:
        _clear_size_alerts(db, [size.id for size in item.sizes])
    db.commit()
    action = "Archived" if item.is_archived else "Unarchived"
    return flash_redirect("/consumables", f"{action} {item.name}.")


# ---------- Size CRUD ----------


@router.post("/consumables/{item_id}/sizes")
def feeder_size_create(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    name: str = Form(""),
    low_stock_at: str = Form("5"),
    max_stock: str = Form(""),
    supplier: str = Form(""),
    restock: bool = Form(True),
    pack_size: str = Form(""),
    pack_cost: str = Form(""),
    unit_cost: str = Form(""),
):
    item = db.get(FeederItem, item_id)
    if item is None or not can_edit(db, user, item):
        return flash_redirect("/consumables", "Feeder not found.")
    name = name.strip()
    if not name:
        return flash_redirect("/consumables", "Size name is required.")
    try:
        threshold = max(0, int(low_stock_at))
    except ValueError:
        return flash_redirect("/consumables", "Low-stock threshold must be a whole number.")
    target = None
    if max_stock.strip():
        try:
            target = max(0, int(max_stock))
        except ValueError:
            return flash_redirect("/consumables", "Restock up to must be a whole number.")
    try:
        parsed_pack_size = _parse_pack_size(pack_size)
        parsed_pack_cost = _parse_price(pack_cost)
        parsed_unit_cost = _parse_price(unit_cost)
    except ValueError as exc:
        return flash_redirect("/consumables", str(exc))
    max_order = max((s.sort_order for s in item.sizes), default=0)
    size = FeederSize(
        feeder_item_id=item.id,
        name=name,
        sort_order=max_order + 1,
        supplier=supplier.strip() or None,
        restock=restock,
    )
    try:
        _apply_pricing(size, parsed_pack_size, parsed_pack_cost, parsed_unit_cost)
    except ValueError as exc:
        return flash_redirect("/consumables", str(exc))
    db.add(size)
    db.flush()  # populate size.id before the stock row's FK needs it
    db.add(
        FeederStock(
            feeder_size_id=size.id, quantity=0, low_stock_at=threshold, max_stock=target
        )
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect("/consumables", f"{name} already exists under {item.name}.")
    return flash_redirect("/consumables", f"Added size {name} to {item.name}.")


@router.post("/consumables/sizes/{size_id}")
def feeder_size_update(
    size_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    name: str = Form(""),
    supplier: str = Form(""),
    low_stock_at: str = Form("5"),
    max_stock: str = Form(""),
    restock: bool = Form(True),
    pack_size: str = Form(""),
    pack_cost: str = Form(""),
    unit_cost: str = Form(""),
):
    """Edit a size's name, supplier, low-stock threshold, restock-up-to
    target, restock flag and pricing. Blank "restock up to" clears the
    target; blank pricing fields clear the stored price."""
    size = _get_size_or_none(db, size_id)
    item = size.item if size is not None else None
    if size is None or item is None or not can_edit(db, user, item):
        return flash_redirect("/consumables", "Feeder size not found.")
    name = name.strip()
    if not name:
        return flash_redirect("/consumables", "Size name is required.")
    try:
        threshold = max(0, int(low_stock_at))
    except ValueError:
        return flash_redirect("/consumables", "Low-stock threshold must be a whole number.")
    target = None
    if max_stock.strip():
        try:
            target = max(0, int(max_stock))
        except ValueError:
            return flash_redirect("/consumables", "Restock up to must be a whole number.")
    try:
        parsed_pack_size = _parse_pack_size(pack_size)
        parsed_pack_cost = _parse_price(pack_cost)
        parsed_unit_cost = _parse_price(unit_cost)
    except ValueError as exc:
        return flash_redirect("/consumables", str(exc))
    old_name = size.name
    size.name = name
    size.supplier = supplier.strip() or None
    try:
        _apply_pricing(size, parsed_pack_size, parsed_pack_cost, parsed_unit_cost)
    except ValueError as exc:
        return flash_redirect("/consumables", str(exc))
    threshold_changed = size.stock is not None and size.stock.low_stock_at != threshold
    restock_changed = size.restock != restock
    size.restock = restock
    if size.stock is not None:
        size.stock.low_stock_at = threshold
        size.stock.max_stock = target
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect("/consumables", f"{name} already exists under {item.name}.")
    if threshold_changed or restock_changed:
        # The open alert's message embeds the old threshold (and whether one
        # is raised at all depends on the threshold and the restock flag) —
        # re-sync it after committing. Turning restock off resolves any
        # leftover alert; turning it on re-raises one if the size is low.
        alert = _sync_low_stock_alert(db, size)
        db.commit()
        if alert is not None:
            scheduler._push_ha(db.get(HASettings, 1), [alert])
            scheduler._push_web([alert])
    return flash_redirect(
        "/consumables", f"Updated {item.name} — {size.name}."
    )


def _price_error(message: str) -> HTMLResponse:
    """Plain-HTML error fragment for the inline price form (HTMX swaps it
    into the form's message slot; status 422 keeps it out of "success")."""
    return HTMLResponse(
        f'<p class="mt-1 text-xs text-red-600 dark:text-red-400">{message}</p>',
        status_code=422,
    )


@router.post("/consumables/sizes/{size_id}/price")
def feeder_size_price(
    size_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    all_keepers: bool = Depends(get_all_keepers),
    pack_size: str = Form(""),
    pack_cost: str = Form(""),
    unit_cost: str = Form(""),
):
    """Inline price edit (HTMX, from the consumables page or the shopping
    list). Saves the size's pricing and returns out-of-place fragments —
    the unit-price badge(s) for this size, every shopping-list line cost
    that references it, and the cart total — so one endpoint keeps both
    pages in sync. HTMX ignores OOB fragments whose target ids are absent
    from the current page, and the form's own message slot receives the
    main-swap content."""
    size = _get_size_or_none(db, size_id)
    item = size.item if size is not None else None
    if size is None or item is None or not can_edit(db, user, item):
        return _price_error("Feeder size not found.")
    try:
        parsed_pack_size = _parse_pack_size(pack_size)
        parsed_pack_cost = _parse_price(pack_cost)
        parsed_unit_cost = _parse_price(unit_cost)
        _apply_pricing(size, parsed_pack_size, parsed_pack_cost, parsed_unit_cost)
    except ValueError as exc:
        return _price_error(str(exc))
    db.commit()
    db.refresh(size)  # unit_price derives from the columns just written
    all_entries = _shopping_entries(db, user, all_keepers)
    entries = [e for e in all_entries if e.get("size_id") == size.id]
    cart = _cart_summary(all_entries)
    return templates.TemplateResponse(
        request,
        "partials/price_fragments.html",
        {
            "size": size,
            "entries": entries,
            "cart": cart,
            "saved_message": "Price saved.",
        },
    )


@router.post("/consumables/sizes/{size_id}/delete")
def feeder_size_delete(
    size_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    size = db.get(FeederSize, size_id)
    item = size.item if size is not None else None
    if size is None or item is None or (item.owner_id != user.id and user.role != "admin"):
        return flash_redirect("/consumables", "Feeder size not found.")
    name = size.name
    # Detach historical feeding logs so they survive the cascade — same
    # pattern as feeder_delete.
    for feeding in db.scalars(
        select(Feeding).where(Feeding.feeder_size_id == size.id)
    ):
        feeding.feeder_size_id = None
    # The DB column has no FK clause (SQLite can't add one), so clear the
    # reptile-profile defaults pointing here — the intended SET NULL. Their
    # active feeding schedules mirror the cleared default (staged; committed
    # with the delete).
    for reptile in db.scalars(
        select(Reptile).where(Reptile.default_feeder_size_id == size.id)
    ):
        reptile.default_feeder_size_id = None
        sync_default_feeder(db, reptile)
    # Resolve this size's open low-stock alert before the cascade removes it.
    _clear_size_alerts(db, [size.id])
    db.delete(size)  # cascades to stock row and ledger rows
    db.commit()
    return flash_redirect("/consumables", f"Deleted {item.name} — {name}.")


@router.post("/consumables/sizes/{size_id}/archive")
def feeder_size_archive(
    size_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """Toggle a single size's archived state.

    Archived sizes drop out of the feeding/schedule/shopping-list dropdowns
    and the low-stock alerts, but their historical feeding rows stay linked
    for reporting. Owners and admins only, matching the item-level archive.
    """
    size = db.get(FeederSize, size_id)
    item = size.item if size is not None else None
    if size is None or item is None or (item.owner_id != user.id and user.role != "admin"):
        return flash_redirect("/consumables", "Feeder size not found.")
    size.is_archived = not size.is_archived
    if size.is_archived:
        _clear_size_alerts(db, [size.id])
    db.commit()
    action = "Archived" if size.is_archived else "Unarchived"
    return flash_redirect("/consumables", f"{action} {item.name} — {size.name}.")


# ---------- Shopping list (per-keeper) ----------


def _bulb_entries(
    db: Session, user: User, all_keepers: bool, overrides: dict[int, ShoppingQtyOverride]
) -> list[dict]:
    """Shopping entries for due bulb replacements.

    Every active ``bulb_replacement`` schedule that is due (its ``next_due_at``
    lands on/before the viewer's local today) and has a bulb size set counts as
    one bulb needed for that enclosure. Sizes needed by several enclosures are
    consolidated into one entry with the total count. When the size's on-hand
    stock already covers everything due, the size is left off the list;
    otherwise the order quantity is the shortfall (or the user's pinned
    override). These entries never raise low-stock alerts — they exist only
    while a replacement cycle is due.
    """
    end_of_today = (
        datetime.strptime(local_today(), "%Y-%m-%d")
        .replace(hour=23, minute=59, second=59, tzinfo=local_tz())
        .astimezone(timezone.utc)
    )
    q = (
        select(Schedule)
        .where(
            Schedule.is_active.is_(True),
            Schedule.kind == "bulb_replacement",
            Schedule.feeder_size_id.isnot(None),
            # Same text boundary as the dashboard's due-today query.
            Schedule.next_due_at <= end_of_today.strftime("%Y-%m-%dT%H:%M:%S") + ".000Z",
        )
        .order_by(Schedule.next_due_at)
    )
    visible = schedule_visible_ids(db, user, all_keepers)
    if visible is not None:
        q = q.where(Schedule.id.in_(visible or [-1]))
    needed: dict[int, int] = {}
    for schedule in db.scalars(q).all():
        needed[schedule.feeder_size_id] = needed.get(schedule.feeder_size_id, 0) + 1
    entries = []
    for size_id, count in needed.items():
        size = db.get(FeederSize, size_id)
        item = size.item if size is not None else None
        if (
            size is None
            or item is None
            or not item.is_active
            or item.is_archived
            or size.is_archived
        ):
            continue
        stock = size.stock
        on_hand = stock.quantity if stock is not None else 0
        if on_hand >= count:
            # Spares on hand cover every due replacement — nothing to buy.
            continue
        override = overrides.get(size.id)
        entries.append(
            {
                "kind": "bulb",
                "id": size.id,
                "size_id": size.id,
                "item_id": item.id,
                "name": f"{item.name} — {size.name}",
                "qty": on_hand,
                "needed": count,
                "order_qty": override.qty if override is not None else count - on_hand,
                "qty_pinned": override is not None,
                "supplier": size.supplier,
                "location": item.storage_location,
                "can_edit": can_edit(db, user, item),
                "last_restocked": format_local_dt(size.last_restocked_at) or None,
                "unit_price": size.unit_price,
                "pack_size": size.pack_size,
                "pack_cost": size.pack_cost,
                "unit_cost": size.unit_cost,
            }
        )
    return entries


def _shopping_entries(db: Session, user: User, all_keepers: bool) -> list[dict]:
    """Flatten what the shopping list shows this user:

    - *auto* entries: every accessible feeder size at/below its low-stock
      threshold (owners, admins, and anyone the feeder is shared with), with
      ``order_qty`` resolved per-user (pinned override → restock-up-to minus
      stock → low-stock threshold) plus whether the user may act on it
      (``can_edit`` on the feeder);
    - *bulb* entries: bulbs needed by due bulb-replacement schedules,
      consolidated per size and skipped when on-hand stock covers them all
      (see ``_bulb_entries``);
    - *manual* entries: the user's own ``shopping_list_items`` rows (custom
      or size-linked), where ``order_qty`` is the entry's desired quantity.

    Shared feeders are actionable by anyone with edit access — a manual row is
    not required; feeders the user has no access to never appear.
    """
    overrides = {
        row.feeder_size_id: row
        for row in db.scalars(
            select(ShoppingQtyOverride).where(ShoppingQtyOverride.user_id == user.id)
        ).all()
    }
    entries = []
    q = select(FeederItem)
    scope = scoped_filter(FeederItem, user, db, "feeder", all_keepers)
    if scope is not None:
        q = q.where(scope)
    for item in db.scalars(q.order_by(FeederItem.name)).all():
        if not item.is_active or item.is_archived:
            continue
        if not item.track_inventory:
            # Untracked consumables (powdered diets, supplements) have no
            # stock count and never surface automatically — add them as
            # manual items when they need restocking.
            continue
        for size in item.sizes:
            if size.is_archived:
                continue
            if not size.restock:
                # Buy-as-needed: no automatic low-stock cart entries. A due
                # bulb cycle still adds the size via _bulb_entries below.
                continue
            stock = size.stock
            if stock is None or stock.quantity > stock.low_stock_at:
                continue
            override = overrides.get(size.id)
            entries.append(
                {
                    "kind": "auto",
                    "id": size.id,
                    "size_id": size.id,
                    "item_id": item.id,
                    "name": f"{item.name} — {size.name}",
                    "qty": stock.quantity,
                    "order_qty": _order_qty(stock, override),
                    "qty_pinned": override is not None,
                    "threshold": stock.low_stock_at,
                    "supplier": size.supplier,
                    "location": item.storage_location,
                    "can_edit": can_edit(db, user, item),
                    "last_restocked": format_local_dt(size.last_restocked_at) or None,
                    "unit_price": size.unit_price,
                    "pack_size": size.pack_size,
                    "pack_cost": size.pack_cost,
                    "unit_cost": size.unit_cost,
                }
            )
    entries.extend(_bulb_entries(db, user, all_keepers, overrides))
    for entry in db.scalars(
        select(ShoppingListItem)
        .where(ShoppingListItem.owner_id == user.id)
        .order_by(ShoppingListItem.created_at.desc(), ShoppingListItem.id)
    ).all():
        size = entry.feeder_size
        if size is not None and size.item is not None and size.item.is_active and not size.item.is_archived:
            name = _size_label(size)
            linked = True
            supplier = size.supplier or entry.supplier
            location = size.item.storage_location
            editable = can_edit(db, user, size.item)
        else:
            if size is not None and size.item is not None:
                # Linked feeder was archived or deactivated — keep the label,
                # but treat the entry as a plain manual item.
                name = f"{size.item.name} — {size.name}"
            else:
                name = entry.custom_name or "Unknown item"
            linked = False
            supplier = entry.supplier
            location = entry.location
            editable = False
        entries.append(
            {
                "kind": "manual",
                "id": entry.id,
                "size_id": size.id if linked else None,
                "name": name,
                "custom_name": entry.custom_name,
                "qty": entry.desired_qty,
                "order_qty": entry.desired_qty,
                "supplier": supplier,
                "location": location,
                "can_edit": editable,
                "purchased": entry.purchased,
                "notes": entry.notes,
                "has_size": linked,
                "unit_price": size.unit_price if linked else None,
                "pack_size": size.pack_size if linked else None,
                "pack_cost": size.pack_cost if linked else None,
                "unit_cost": size.unit_cost if linked else None,
            }
        )
    return entries


def _shopping_groups(entries: list[dict], supplier: str, location: str) -> list[dict]:
    """Filter entries by supplier/location, then group them: supplier groups
    first (sorted), then storage-location groups, then an "Unspecified" bucket
    for entries with neither."""

    def matches(entry: dict) -> bool:
        if supplier and entry["supplier"] != supplier:
            return False
        if location and entry["location"] != location:
            return False
        return True

    entries = [entry for entry in entries if matches(entry)]
    groups: dict[tuple, dict] = {}
    for entry in entries:
        if entry["supplier"]:
            key = ("supplier", entry["supplier"])
            label = entry["supplier"]
            is_supplier = True
        elif entry["location"]:
            key = ("location", entry["location"])
            label = entry["location"]
            is_supplier = False
        else:
            key = ("location", None)
            label = "Unspecified"
            is_supplier = False
        group = groups.setdefault(key, {"key": key, "label": label, "is_supplier": is_supplier, "entries": []})
        group["entries"].append(entry)
    ordered = sorted(
        groups.values(), key=lambda g: (not g["is_supplier"], g["label"].lower())
    )
    return ordered


def _cart_summary(entries: list[dict]) -> dict:
    """Estimated cost breakdown for the shopping list's summary card.

    Structure, per the summary card's layout: a subtotal per storage location
    for the auto/bulb suggested entries, then a separate subtotal for manually
    added items, then the estimated total at the bottom. Purchased manual
    items are excluded — they're already in the fridge. Entries whose size
    has no price yet are counted in ``unpriced`` instead of silently
    contributing $0, so the total is honest about what's missing.
    """
    locations: dict[str, dict] = {}
    manual_total = 0.0
    manual_count = 0
    manual_unpriced = 0
    total = 0.0
    unpriced = 0
    for entry in entries:
        if entry["kind"] == "manual" and entry.get("purchased"):
            continue
        price = entry.get("unit_price")
        qty = entry.get("order_qty") or 0
        line = price * qty if price is not None else None
        if line is None:
            unpriced += 1
        else:
            total += line
        if entry["kind"] == "manual":
            manual_count += 1
            if line is None:
                manual_unpriced += 1
            else:
                manual_total += line
        else:
            label = entry.get("location") or "Unspecified"
            bucket = locations.setdefault(
                label, {"label": label, "total": 0.0, "count": 0, "unpriced": 0}
            )
            bucket["count"] += 1
            if line is None:
                bucket["unpriced"] += 1
            else:
                bucket["total"] += line
    return {
        "locations": sorted(locations.values(), key=lambda b: b["label"].lower()),
        "manual_total": manual_total,
        "manual_count": manual_count,
        "manual_unpriced": manual_unpriced,
        "total": total,
        "unpriced": unpriced,
        "count": sum(1 for e in entries if not (e["kind"] == "manual" and e.get("purchased"))),
    }


@router.get("/consumables/shopping-list")
def shopping_list_page(
    request: Request,
    supplier: str = "",
    location: str = "",
    all_keepers: bool = Depends(get_all_keepers),
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if user is None:
        return _login_redirect()
    entries = _shopping_entries(db, user, all_keepers)
    suppliers = sorted({e["supplier"] for e in entries if e["supplier"]})
    locations = sorted({e["location"] for e in entries if e["location"]})
    size_q = select(FeederSize).join(
        FeederItem, FeederSize.feeder_item_id == FeederItem.id
    )
    scope = scoped_filter(FeederItem, user, db, "feeder", all_keepers)
    if scope is not None:
        size_q = size_q.where(scope)
    size_q = size_q.where(FeederItem.is_active.is_(True), FeederItem.is_archived.is_(False))
    size_q = size_q.where(FeederSize.is_archived.is_(False))
    sizes = [
        {"id": size.id, "label": _size_label(size)}
        for size in db.scalars(size_q.order_by(FeederItem.name, FeederSize.name)).all()
    ]
    if supplier not in ("", None) and supplier not in suppliers:
        supplier = ""
    if location not in ("", None) and location not in locations:
        location = ""
    return _render(
        request,
        "shopping_list.html",
        {
            "user": user,
            "settings": get_settings(),
            "groups": _shopping_groups(entries, supplier, location),
            "cart": _cart_summary(entries),
            "suppliers": suppliers,
            "locations": locations,
            "sizes": sizes,
            "supplier": supplier,
            "location": location,
            "unpurchased_count": sum(
                1 for e in entries if e["kind"] == "manual" and not e["purchased"]
            ),

        },
    )


@router.post("/consumables/shopping-list/items")
def shopping_item_add(
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    feeder_size_id: str = Form(""),
    custom_name: str = Form(""),
    supplier: str = Form(""),
    location: str = Form(""),
    desired_qty: str = Form("1"),
    notes: str = Form(""),
):
    name = custom_name.strip()
    size = None
    if feeder_size_id.strip():
        try:
            size = db.get(FeederSize, int(feeder_size_id))
        except ValueError:
            size = None
        if (
            size is None
            or size.item is None
            or not size.item.is_active
            or size.item.is_archived
            or size.is_archived
            or not can_view(db, user, size.item)
        ):
            return flash_redirect("/consumables/shopping-list", "That feeder size is not available.")
    if not name and size is None:
        return flash_redirect("/consumables/shopping-list", "Pick a feeder size or enter an item name.")
    try:
        qty = max(1, int(desired_qty))
    except ValueError:
        return flash_redirect("/consumables/shopping-list", "Quantity must be a whole number.")
    db.add(
        ShoppingListItem(
            owner_id=user.id,
            feeder_size_id=size.id if size is not None else None,
            custom_name=name or None,
            supplier=supplier.strip() or None,
            location=location.strip() or None,
            desired_qty=qty,
            notes=notes.strip() or None,
        )
    )
    db.commit()
    label = name or f"{size.item.name} — {size.name}"
    return flash_redirect("/consumables/shopping-list", f"Added {label} to your shopping list.")


@router.post("/consumables/shopping-list/items/{item_id}")
def shopping_item_update(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    desired_qty: str = Form("1"),
    custom_name: str | None = Form(None),
    supplier: str | None = Form(None),
    location: str | None = Form(None),
    notes: str | None = Form(None),
):
    """Update a manual shopping-list entry.

    ``desired_qty`` is always applied (the original quick qty form). The
    other fields use ``None`` sentinels: the edit form submits them only
    when the entry is a free-form item (a size-linked entry's name and
    location are derived from the feeder and hidden), so an absent field
    means "leave as-is" while an empty string means "clear it".
    """
    entry = db.get(ShoppingListItem, item_id)
    if entry is None or entry.owner_id != user.id:
        return flash_redirect("/consumables/shopping-list", "Shopping list item not found.")
    try:
        qty = max(1, int(desired_qty))
    except ValueError:
        return flash_redirect("/consumables/shopping-list", "Quantity must be a whole number.")
    entry.desired_qty = qty
    if custom_name is not None:
        entry.custom_name = custom_name.strip() or None
    if supplier is not None:
        entry.supplier = supplier.strip() or None
    if location is not None:
        entry.location = location.strip() or None
    if notes is not None:
        entry.notes = notes.strip() or None
    db.commit()
    label = entry.custom_name or (entry.feeder_size.name if entry.feeder_size else None) or "item"
    return flash_redirect("/consumables/shopping-list", f"Updated {label}.")


@router.post("/consumables/shopping-list/items/{item_id}/toggle")
def shopping_item_toggle(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    entry = db.get(ShoppingListItem, item_id)
    if entry is None or entry.owner_id != user.id:
        return flash_redirect("/consumables/shopping-list", "Shopping list item not found.")
    entry.purchased = not entry.purchased
    db.commit()
    state = "purchased" if entry.purchased else "back on your list"
    return flash_redirect("/consumables/shopping-list", f"Marked item as {state}.")


@router.post("/consumables/shopping-list/items/{item_id}/delete")
def shopping_item_delete(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    entry = db.get(ShoppingListItem, item_id)
    if entry is None or entry.owner_id != user.id:
        return flash_redirect("/consumables/shopping-list", "Shopping list item not found.")
    name = entry.custom_name or (entry.feeder_size.name if entry.feeder_size else "item")
    db.delete(entry)
    db.commit()
    return flash_redirect("/consumables/shopping-list", f"Removed {name} from your shopping list.")


@router.post("/consumables/shopping-list/items/{item_id}/restock")
def shopping_item_restock(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """One-click "Mark Restocked" for a manual entry linked to a feeder size.

    Restocks the size by the entry's desired quantity (the same path as the
    manual adjust form: stock total, ledger row, last_restocked_at, alerts)
    and checks the entry off.
    """
    entry = db.get(ShoppingListItem, item_id)
    if entry is None or entry.owner_id != user.id:
        return flash_redirect("/consumables/shopping-list", "Shopping list item not found.")
    size = _get_size_or_none(db, entry.feeder_size_id)
    if size is None or not can_edit(db, user, size.item):
        return flash_redirect(
            "/consumables/shopping-list", "That item is no longer linked to an active feeder size."
        )
    stock = size.stock
    if stock is None:  # defensive; stock rows are created with each size
        stock = FeederStock(feeder_size_id=size.id)
        db.add(stock)
    try:
        low_stock_alert = _apply_adjustment(db, size, stock, "restock", entry.desired_qty, "", user)
    except ValueError as exc:
        return flash_redirect("/consumables/shopping-list", str(exc))
    entry.purchased = True
    db.commit()
    # A small restock can leave stock at/below the threshold — push if the
    # alert was created or re-opened (rare; normally restocks resolve it).
    if low_stock_alert is not None:
        scheduler._push_ha(db.get(HASettings, 1), [low_stock_alert])
        scheduler._push_web([low_stock_alert])
    return flash_redirect(
        "/consumables/shopping-list",
        f"{size.item.name} — {size.name}: restocked {entry.desired_qty}, now {stock.quantity} in stock.",
    )


@router.post("/consumables/sizes/{size_id}/restock")
def feeder_size_restock(
    size_id: int,
    qty: int | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """One-click "Mark Restocked" for an auto entry.

    Restocks the size by its order quantity — a ``qty`` form field when the
    caller supplied one (the shopping list sends the displayed bulb-shortfall
    quantity) — else this user's pinned override, else restock-up-to minus
    stock, else the low-stock threshold (enough to clear the low-stock state)
    — gated by ``can_edit`` on the feeder so anyone the feeder is edit-shared
    with can act, no shopping list row required.
    """
    size = _get_size_or_none(db, size_id)
    if size is None or not can_edit(db, user, size.item):
        return flash_redirect("/consumables/shopping-list", "Feeder size not found.")
    stock = size.stock
    if stock is None:  # defensive; stock rows are created with each size
        stock = FeederStock(feeder_size_id=size.id)
        db.add(stock)
    override = db.scalar(
        select(ShoppingQtyOverride).where(
            ShoppingQtyOverride.user_id == user.id,
            ShoppingQtyOverride.feeder_size_id == size.id,
        )
    )
    quantity = qty if qty is not None else _order_qty(stock, override)
    try:
        low_stock_alert = _apply_adjustment(db, size, stock, "restock", quantity, "", user)
    except ValueError as exc:
        return flash_redirect("/consumables/shopping-list", str(exc))
    db.commit()
    # A pinned override smaller than the gap can leave stock at/below the
    # threshold — push if the alert was created or re-opened.
    if low_stock_alert is not None:
        scheduler._push_ha(db.get(HASettings, 1), [low_stock_alert])
        scheduler._push_web([low_stock_alert])
    return flash_redirect(
        "/consumables/shopping-list",
        f"{size.item.name} — {size.name}: restocked {quantity}, now {stock.quantity} in stock.",
    )


@router.post("/consumables/sizes/{size_id}/order-qty")
def feeder_size_order_qty(
    size_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    qty: str = Form("1"),
):
    """Pin this user's order quantity for a low-stock size.

    Overrides the automatic quantity (restock-up-to minus stock, else the
    low-stock threshold) for every entry of this size on this user's shopping
    list, until reset. Per-user: it only affects this user's list.
    """
    size = _get_size_or_none(db, size_id)
    if size is None or not can_edit(db, user, size.item):
        return flash_redirect("/consumables/shopping-list", "Feeder size not found.")
    try:
        quantity = max(1, int(qty))
    except ValueError:
        return flash_redirect("/consumables/shopping-list", "Order quantity must be a whole number.")
    override = db.scalar(
        select(ShoppingQtyOverride).where(
            ShoppingQtyOverride.user_id == user.id,
            ShoppingQtyOverride.feeder_size_id == size.id,
        )
    )
    if override is None:
        db.add(ShoppingQtyOverride(user_id=user.id, feeder_size_id=size.id, qty=quantity))
    else:
        override.qty = quantity
    db.commit()
    return flash_redirect(
        "/consumables/shopping-list",
        f"Order quantity for {size.item.name} — {size.name} set to {quantity}.",
    )


@router.post("/consumables/sizes/{size_id}/order-qty/reset")
def feeder_size_order_qty_reset(
    size_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """Clear this user's pinned order quantity for a size, back to the
    automatic restock-up-to / low-stock-threshold behavior."""
    size = _get_size_or_none(db, size_id)
    if size is None or not can_edit(db, user, size.item):
        return flash_redirect("/consumables/shopping-list", "Feeder size not found.")
    override = db.scalar(
        select(ShoppingQtyOverride).where(
            ShoppingQtyOverride.user_id == user.id,
            ShoppingQtyOverride.feeder_size_id == size.id,
        )
    )
    if override is not None:
        db.delete(override)
        db.commit()
        return flash_redirect(
            "/consumables/shopping-list",
            f"Order quantity for {size.item.name} — {size.name} reset to automatic.",
        )
    return flash_redirect(
        "/consumables/shopping-list",
        f"No custom order quantity was set for {size.item.name} — {size.name}.",
    )


# ---------- Stock adjustments (restock / waste / correction) ----------


@router.post("/consumables/sizes/{size_id}/adjust")
def feeder_stock_adjust(
    size_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    kind: str = Form("restock"),
    quantity: str = Form(""),
    note: str = Form(""),
):
    size = _get_size_or_none(db, size_id)
    if size is None or not can_edit(db, user, size.item):
        return flash_redirect("/consumables", "Feeder size not found.")
    stock = size.stock
    if stock is None:  # defensive; stock rows are created with each size
        stock = FeederStock(feeder_size_id=size.id)
        db.add(stock)
    if kind not in ADJUST_KINDS:
        kind = "restock"
    try:
        quantity_int = int(quantity)
    except ValueError:
        return flash_redirect("/consumables", "Amount must be a whole number.")
    try:
        low_stock_alert = _apply_adjustment(db, size, stock, kind, quantity_int, note.strip(), user)
    except ValueError as exc:
        return flash_redirect("/consumables", str(exc))
    db.commit()
    # Push after the commit — _push_ha opens its own session and only logs
    # a warning on failure, so a bad HA state never fails the adjustment.
    # A discard/correction that drops stock to/below the threshold raises
    # (or re-opens) the alert here, the same way a feeding does.
    if low_stock_alert is not None:
        scheduler._push_ha(db.get(HASettings, 1), [low_stock_alert])
        scheduler._push_web([low_stock_alert])
    item, label = size.item, ADJUST_LABELS[kind]
    # Corrections can go either way — show the sign so the flash reads
    # "correction -3" vs "correction +3". Restock/discard are always
    # positive, so abs() is just for display safety there.
    if kind == "correction":
        amount_text = f"{quantity_int:+d}"
    else:
        amount_text = str(abs(quantity_int))
    return flash_redirect(
        "/consumables",
        f"{item.name} — {size.name}: {label} {amount_text}, now {stock.quantity} in stock.",
    )


# ---------- Sharing ----------


@router.post("/consumables/{item_id}/share")
def feeder_share(
    item_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    user_id: int = Form(...),
    permission: str = Form("view"),
):
    if user is None:
        return _login_redirect()
    if permission not in ("view", "edit"):
        permission = "view"
    item = db.get(FeederItem, item_id)
    if item is None or not can_view(db, user, item):
        return flash_redirect("/consumables", "Feeder not found.")
    if not can_edit(db, user, item) or not can_manage(user):
        return flash_redirect("/consumables", "Only the owner or an admin can manage shares.")
    target = db.get(User, user_id)
    if target is None:
        return flash_redirect("/consumables", "Unknown user.")
    if target.id == item.owner_id:
        return flash_redirect(f"/consumables", f"{target.display_name} already owns this feeder.")
    existing = db.scalar(
        select(ResourceShare).where(
            ResourceShare.resource_type == "feeder",
            ResourceShare.resource_id == item.id,
            ResourceShare.shared_with_user_id == user_id,
        )
    )
    if existing:
        existing.permission = permission
        message = f"Updated share: {target.display_name} can now {permission} this feeder."
    else:
        db.add(
            ResourceShare(
                resource_type="feeder",
                resource_id=item.id,
                shared_with_user_id=user_id,
                permission=permission,
            )
        )
        message = f"Shared with {target.display_name} ({permission})."
    db.commit()
    return flash_redirect("/consumables", message)


@router.post("/consumables/{item_id}/unshare")
def feeder_unshare(
    item_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    user_id: int = Form(...),
):
    if user is None:
        return _login_redirect()
    item = db.get(FeederItem, item_id)
    if item is None or not can_view(db, user, item):
        return flash_redirect("/consumables", "Feeder not found.")
    if not can_edit(db, user, item) or not can_manage(user):
        return flash_redirect("/consumables", "Only the owner or an admin can manage shares.")
    share = db.scalar(
        select(ResourceShare).where(
            ResourceShare.resource_type == "feeder",
            ResourceShare.resource_id == item.id,
            ResourceShare.shared_with_user_id == user_id,
        )
    )
    if share is not None:
        db.delete(share)
        db.commit()
        message = "Share removed."
    else:
        message = "No share to remove."
    return flash_redirect("/consumables", message)


@router.post("/consumables/{item_id}/transfer")
def feeder_transfer(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    target_user_id: int = Form(...),
):
    """Transfer ownership of a feeder to another keeper or admin.

    Gated to owners and admins only. Sizes, stock, history and shopping
    list entries all hang off the item, so they follow automatically.
    Any share row the new owner had on this feeder is removed —
    ownership replaces them.
    """
    item = db.get(FeederItem, item_id)
    if item is None or not (item.owner_id == user.id or user.role == "admin"):
        return flash_redirect("/consumables", "Feeder not found.")
    target = db.get(User, target_user_id)
    if target is None or target.role not in ("keeper", "admin"):
        return flash_redirect("/consumables", "Transfer needs a keeper or admin.")
    target_name = target.display_name or target.email
    if target.id == item.owner_id:
        return flash_redirect("/consumables", f"{target_name} already owns this feeder.")
    db.execute(
        delete(ResourceShare).where(
            ResourceShare.resource_type == "feeder",
            ResourceShare.resource_id == item.id,
            ResourceShare.shared_with_user_id == target.id,
        )
    )
    item.owner_id = target.id
    db.commit()
    return flash_redirect("/consumables", f"Transferred {item.name} to {target_name}.")

"""Feeder inventory: item/size CRUD plus stock adjustments.

Every stock change (restock, waste, correction) updates the running total in
``feeder_stock`` and appends a ``stock_movements`` ledger row in the same
transaction, so the ledger is the audit trail and the total is always
reconstructable from it. Dropping to/below ``low_stock_at`` raises a
deduplicated ``low_stock`` alert; back above the threshold resolves it.
"""
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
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
from ..config import get_settings
from ..database import get_db
from ..models import (
    Alert,
    FeederItem,
    FeederSize,
    FeederStock,
    ResourceShare,
    StockMovement,
    User,
    utcnow,
)
from ..scoping import can_edit, can_manage, can_view, owner_display_name, scoped_filter

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")

CATEGORIES = ["rodent", "roach", "insect", "worm", "other"]
ADJUST_KINDS = ["restock", "waste", "correction"]
ADJUST_LABELS = {"restock": "restocked", "waste": "discarded", "correction": "correction"}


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
    if size is None or size.item is None or not size.item.is_active:
        return None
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
    return {
        "shares": shares,
        "other_users": (
            db.scalars(select(User).where(User.id != user.id).order_by(User.display_name)).all()
            if can and can_manage(user)
            else []
        ),
        "can_manage_shares": can and can_manage(user),
        "owner_name": owner_display_name(db, user, item),
    }


def _low_stock_alert(db: Session, stock: FeederStock, size: FeederSize) -> None:
    """Raise (dedupe) a low-stock alert when quantity is at/below the threshold."""
    if stock.quantity > stock.low_stock_at:
        return
    key = f"low_stock:feeder_size:{size.id}"
    # One row per key (dedupe_key is UNIQUE): an already-open alert is left
    # alone; a resolved one is re-opened — message/timestamp refreshed — when
    # stock drops back to/below the threshold.
    existing = db.scalar(select(Alert).where(Alert.dedupe_key == key))
    message = f"{size.item.name} — {size.name}: {stock.quantity} left (threshold {stock.low_stock_at})"
    if existing is not None:
        if existing.resolved_at is None:
            return
        existing.resolved_at = None
        existing.message = message
        existing.created_at = utcnow()
        return
    db.add(
        Alert(
            kind="low_stock",
            reference_type="feeder_size",
            reference_id=size.id,
            message=message,
            dedupe_key=key,
        )
    )


def _resolve_low_stock_alert(db: Session, stock: FeederStock, size: FeederSize) -> None:
    if stock.quantity <= stock.low_stock_at:
        return
    key = f"low_stock:feeder_size:{size.id}"
    existing = db.scalar(select(Alert).where(Alert.dedupe_key == key, Alert.resolved_at.is_(None)))
    if existing is not None:
        existing.resolved_at = utcnow()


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


def _apply_adjustment(
    db: Session, size: FeederSize, stock: FeederStock, kind: str, quantity: int, note: str, user: User
) -> FeederStock:
    """Apply one stock movement: update the total + append the ledger row atomically."""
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
    db.add(
        StockMovement(
            feeder_size_id=size.id,
            delta=delta,
            reason=kind,
            user_id=user.id,
            note=note or None,
        )
    )
    _low_stock_alert(db, stock, size)
    _resolve_low_stock_alert(db, stock, size)
    return stock


# ---------- Item list (also the stock overview) ----------


@router.get("/feeders")
def feeder_list(
    request: Request,
    location: str = "",
    all_keepers: bool = False,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if user is None:
        return _login_redirect()
    q = select(FeederItem)
    scope = scoped_filter(FeederItem, user, db, "feeder", all_keepers)
    if scope is not None:
        q = q.where(scope)
    items = db.scalars(q.order_by(FeederItem.name)).all()
    all_locations = sorted({i.storage_location for i in items if i.storage_location})
    if location:
        items = [i for i in items if i.storage_location == location]
    size_ids = [size.id for item in items for size in item.sizes]
    recent_movements = (
        db.scalars(
            select(StockMovement)
            .where(StockMovement.feeder_size_id.in_(size_ids))
            .order_by(StockMovement.created_at.desc())
            .limit(25)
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
            "categories": CATEGORIES,
            "adjust_kinds": ADJUST_KINDS,
            "adjust_labels": ADJUST_LABELS,
            "recent_movements": recent_movements,
            "share_contexts": {item.id: _share_context(db, user, item) for item in items},
            "all_locations": all_locations,
            "location": location,
            "can_all_keepers": user.role == "admin",
            "all_keepers": all_keepers,
        },
    )


# ---------- Item CRUD ----------


@router.post("/feeders")
def feeder_create(
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    name: str = Form(""),
    category: str = Form("other"),
    storage_location: str = Form(""),
):
    name = name.strip()
    if not name:
        return flash_redirect("/feeders", "Feeder name is required.")
    if category not in CATEGORIES:
        category = "other"
    db.add(
        FeederItem(
            name=name,
            category=category,
            storage_location=storage_location.strip() or None,
            owner_id=user.id,
        )
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect("/feeders", f"A feeder named {name} already exists.")
    return flash_redirect("/feeders", f"Created feeder {name}.")


@router.post("/feeders/{item_id}")
def feeder_update(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    name: str = Form(""),
    category: str = Form("other"),
    is_active: bool = Form(True),
    storage_location: str = Form(""),
):
    item = db.get(FeederItem, item_id)
    if item is None or not can_edit(db, user, item):
        return flash_redirect("/feeders", "Feeder not found.")
    name = name.strip()
    if not name:
        return flash_redirect("/feeders", "Feeder name is required.")
    if category not in CATEGORIES:
        category = "other"
    item.name = name
    item.category = category
    item.is_active = is_active
    item.storage_location = storage_location.strip() or None
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect("/feeders", f"A feeder named {name} already exists.")
    return flash_redirect("/feeders", f"Updated feeder {name}.")


@router.post("/feeders/{item_id}/delete")
def feeder_delete(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """Hard delete: removes the item, its sizes, stock, and ledger rows.

    Gated to owners and admins: other keepers can't delete someone else's
    feeder, and viewers are read-only.
    """
    item = db.get(FeederItem, item_id)
    if item is None or (item.owner_id != user.id and user.role != "admin"):
        return flash_redirect("/feeders", "Feeder not found.")
    name = item.name
    # Collect size ids before the cascade removes them, then resolve any
    # open low-stock alerts they own (alerts are not cascaded).
    _clear_size_alerts(db, [size.id for size in item.sizes])
    db.delete(item)  # cascades to sizes, stock rows, and ledger rows
    db.commit()
    return flash_redirect("/feeders", f"Deleted feeder {name}.")


# ---------- Size CRUD ----------


@router.post("/feeders/{item_id}/sizes")
def feeder_size_create(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    name: str = Form(""),
    low_stock_at: str = Form("5"),
):
    item = db.get(FeederItem, item_id)
    if item is None or not can_edit(db, user, item):
        return flash_redirect("/feeders", "Feeder not found.")
    name = name.strip()
    if not name:
        return flash_redirect("/feeders", "Size name is required.")
    try:
        threshold = max(0, int(low_stock_at))
    except ValueError:
        return flash_redirect("/feeders", "Low-stock threshold must be a whole number.")
    max_order = max((s.sort_order for s in item.sizes), default=0)
    size = FeederSize(
        feeder_item_id=item.id,
        name=name,
        sort_order=max_order + 1,
    )
    db.add(size)
    db.flush()  # populate size.id before the stock row's FK needs it
    db.add(FeederStock(feeder_size_id=size.id, quantity=0, low_stock_at=threshold))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect("/feeders", f"{name} already exists under {item.name}.")
    return flash_redirect("/feeders", f"Added size {name} to {item.name}.")


@router.post("/feeders/sizes/{size_id}/delete")
def feeder_size_delete(
    size_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    size = db.get(FeederSize, size_id)
    item = size.item if size is not None else None
    if size is None or item is None or not can_edit(db, user, item):
        return flash_redirect("/feeders", "Feeder size not found.")
    name = size.name
    # Resolve this size's open low-stock alert before the cascade removes it.
    _clear_size_alerts(db, [size.id])
    db.delete(size)  # cascades to stock row and ledger rows
    db.commit()
    return flash_redirect("/feeders", f"Deleted {item.name} — {name}.")


# ---------- Stock adjustments (restock / waste / correction) ----------


@router.post("/feeders/sizes/{size_id}/adjust")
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
        return flash_redirect("/feeders", "Feeder size not found.")
    stock = size.stock
    if stock is None:  # defensive; stock rows are created with each size
        stock = FeederStock(feeder_size_id=size.id)
        db.add(stock)
    if kind not in ADJUST_KINDS:
        kind = "restock"
    try:
        quantity_int = int(quantity)
    except ValueError:
        return flash_redirect("/feeders", "Amount must be a whole number.")
    try:
        _apply_adjustment(db, size, stock, kind, quantity_int, note.strip(), user)
    except ValueError as exc:
        return flash_redirect("/feeders", str(exc))
    db.commit()
    item, label = size.item, ADJUST_LABELS[kind]
    return flash_redirect(
        "/feeders",
        f"{item.name} — {size.name}: {label} {abs(quantity_int)}, now {stock.quantity} in stock.",
    )


# ---------- Sharing ----------


@router.post("/feeders/{item_id}/share")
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
        return flash_redirect("/feeders", "Feeder not found.")
    if not can_edit(db, user, item) or not can_manage(user):
        return flash_redirect("/feeders", "Only the owner or an admin can manage shares.")
    target = db.get(User, user_id)
    if target is None:
        return flash_redirect("/feeders", "Unknown user.")
    if target.id == item.owner_id:
        return flash_redirect(f"/feeders", f"{target.display_name} already owns this feeder.")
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
    return flash_redirect("/feeders", message)


@router.post("/feeders/{item_id}/unshare")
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
        return flash_redirect("/feeders", "Feeder not found.")
    if not can_edit(db, user, item) or not can_manage(user):
        return flash_redirect("/feeders", "Only the owner or an admin can manage shares.")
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
    return flash_redirect("/feeders", message)

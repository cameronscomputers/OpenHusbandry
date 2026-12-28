"""Shared bulb-change bookkeeping (manual logs from the enclosure page and
the quick-actions card).

A bulb change records a ``BulbChange`` row — no ``Event`` row, because the
``events`` type CHECK constraint has no bulb type. When the chosen bulb size
belongs to a tracked, unarchived consumable and the caller asked to deduct,
the recorded quantity comes off the ledger with a ``replacement`` stock
movement — the same pattern as the schedule-done bulb branch in
``schedules.py``.

``occurred_at`` follows the due-instant convention: the selected local date
stored as its local midnight expressed in UTC, so manual changes sort
chronologically against feedings in the recent-activity feed.

Recorded changes are editable/deletable from the enclosure page: deletion
returns the deducted bulbs to stock and edits adjust by the difference. The
deduction movement is stamped ``note="bulb-change:<id>"`` so the ledger link
can be found again later (see ``bulb_change_deducted`` /
``reverse_bulb_change_stock``).
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import BulbChange, Enclosure, FeederSize, FeederStock, StockMovement, User, utcnow
from ..timeutil import local_today, local_tz


def _movement_note(change_id: int) -> str:
    """The ``StockMovement.note`` stamp linking a deduction to its change."""
    return f"bulb-change:{change_id}"


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _local_midnight_utc(date_str: str) -> str:
    """A ``YYYY-MM-DD`` local date as the app's UTC text: its local midnight
    expressed in UTC (same convention as ``schedules.next_due_at``)."""
    day = datetime.strptime(date_str, "%Y-%m-%d")
    local = day.replace(tzinfo=local_tz())
    return _fmt(local.astimezone(timezone.utc))


def record_bulb_change(
    db: Session,
    *,
    enclosure: Enclosure,
    bulb_size: FeederSize | None,
    user: User,
    date_str: str = "",
    notes: str = "",
    quantity: int = 1,
    deduct: bool = True,
) -> tuple[bool, str]:
    """Log a bulb change and (when asked) deduct that many bulbs from stock.

    ``date_str`` is a local ``YYYY-MM-DD``; empty means today. ``quantity`` is
    the number of bulbs replaced (always >= 1). Returns ``(ok, message)`` —
    ``ok`` is False with an out-of-stock message when the caller asked to
    deduct but the size's stock can't cover the quantity; nothing is written
    in that case (the change is logged on a resubmit with deduction off).
    Untracked or archived items are never deducted, mirroring the
    schedule-done bulb branch. The deduction movement is stamped with the
    change's id (``note="bulb-change:<id>"``) so edit/delete can find the
    ledger link again.
    """
    occurred_at = _local_midnight_utc(date_str or local_today())
    quantity = max(1, int(quantity))

    # Insert the change first (flushed, not committed) so the deduction
    # movement can carry its id as a ledger stamp.
    change = BulbChange(
        enclosure_id=enclosure.id,
        bulb_size_id=bulb_size.id if bulb_size is not None else None,
        occurred_at=occurred_at,
        notes=notes.strip() or None,
        quantity=quantity,
        user_id=user.id,
    )
    db.add(change)
    db.flush()

    deducted = ""
    if deduct and bulb_size is not None:
        item = bulb_size.item
        if item.track_inventory and not item.is_archived:
            stock = bulb_size.stock
            if stock is None:
                stock = FeederStock(feeder_size_id=bulb_size.id)
                db.add(stock)
            if stock.quantity < quantity:
                db.rollback()
                return (
                    False,
                    f"Not enough stock for {item.name} — {bulb_size.name} "
                    f"({stock.quantity} on hand, {quantity} needed); restock first.",
                )
            stock.quantity -= quantity
            stock.updated_at = utcnow()
            db.add(
                StockMovement(
                    feeder_size_id=bulb_size.id,
                    delta=-quantity,
                    reason="replacement",
                    feeding_id=None,
                    user_id=user.id,
                    note=_movement_note(change.id),
                )
            )
            deducted = f" — {quantity} {item.name} {bulb_size.name} deducted from stock"

    db.commit()
    where = f" for {enclosure.name}" if enclosure.name else ""
    # The deducted text already carries the count; mention it only when
    # nothing was taken off the ledger.
    count_note = ""
    if not deducted:
        plural = "s" if quantity != 1 else ""
        count_note = f" ({quantity} bulb{plural})"
    return True, f"Bulb change logged{where}{deducted}{count_note}."


def bulb_change_deducted(db: Session, change: BulbChange) -> bool:
    """Whether recording ``change`` actually took bulbs off the ledger.

    Changes carry a ``StockMovement`` stamped ``note="bulb-change:<id>"``
    when a deduction was made — that stamp is ground truth. Rows recorded
    without a stamp fall back to the insert-time rule (the only case
    ``record_bulb_change`` ever deducted: a size whose item is tracked and
    unarchived), which is the best available guess for legacy rows."""
    tagged = db.scalar(
        select(StockMovement).where(StockMovement.note == _movement_note(change.id))
    )
    if tagged is not None:
        return True
    item = change.bulb_size.item if change.bulb_size is not None else None
    return item is not None and item.track_inventory and not item.is_archived


def edit_bulb_change(
    db: Session,
    *,
    change: BulbChange,
    bulb_size: FeederSize | None,
    user: User,
    date_str: str = "",
    notes: str = "",
    quantity: int = 1,
    deduct: bool = True,
) -> tuple[bool, str]:
    """Update a logged bulb change, keeping stock in sync.

    Stock is adjusted by the difference between the old and new deduction:
    bulbs the original record took off the ledger go back, and the new
    quantity (when it asks to deduct a tracked, unarchived size) comes off.
    An edit that leaves the deduction state, size and quantity untouched
    only refreshes date/notes. Returns ``(ok, message)``; on an
    out-of-stock edit nothing is written."""
    quantity = max(1, int(quantity))
    item = bulb_size.item if bulb_size is not None else None
    # Same rule as record_bulb_change: only a tracked, unarchived size has
    # live stock to deduct.
    new_deduct = deduct and bulb_size is not None and item is not None and item.track_inventory and not item.is_archived
    old_deduct = bulb_change_deducted(db, change)

    if old_deduct == new_deduct and (
        not new_deduct
        or (
            change.bulb_size_id == (bulb_size.id if bulb_size is not None else None)
            and change.quantity == quantity
        )
    ):
        # No stock movement either way — plain field update.
        change.occurred_at = _local_midnight_utc(date_str or local_today())
        change.notes = notes.strip() or None
        change.quantity = quantity
        change.bulb_size_id = bulb_size.id if bulb_size is not None else None
        db.commit()
        return True, "Bulb change updated."

    # Stock is involved: reverse the old deduction first (if any), then
    # apply the new one. The stamped movement — if there is one — is the
    # ground truth for what to put back; it is removed afterwards so the
    # ledger keeps exactly one replacement movement per change, carrying
    # the current state.
    if old_deduct:
        restored = reverse_bulb_change_stock(db, change, user, note=f"bulb change #{change.id} edited")
        tagged = db.scalar(
            select(StockMovement).where(StockMovement.note == _movement_note(change.id))
        )
        if tagged is not None:
            db.delete(tagged)
    else:
        restored = 0

    if new_deduct:
        stock = bulb_size.stock
        if stock is None:
            stock = FeederStock(feeder_size_id=bulb_size.id)
            db.add(stock)
        if stock.quantity < quantity:
            db.rollback()
            return (
                False,
                f"Not enough stock for {item.name} — {bulb_size.name} "
                f"({stock.quantity} on hand, {quantity} needed); restock first.",
            )
        stock.quantity -= quantity
        stock.updated_at = utcnow()
        db.add(
            StockMovement(
                feeder_size_id=bulb_size.id,
                delta=-quantity,
                reason="replacement",
                feeding_id=None,
                user_id=user.id,
                note=_movement_note(change.id),
            )
        )

    change.occurred_at = _local_midnight_utc(date_str or local_today())
    change.notes = notes.strip() or None
    change.quantity = quantity
    change.bulb_size_id = bulb_size.id if bulb_size is not None else None
    db.commit()

    if new_deduct:
        return True, f"Bulb change updated — {quantity} {item.name} {bulb_size.name} deducted from stock."
    if old_deduct:
        plural = "s" if restored != 1 else ""
        return True, f"Bulb change updated — {restored} bulb{plural} returned to stock."
    return True, "Bulb change updated."


def delete_bulb_change(db: Session, change: BulbChange, user: User) -> str:
    """Remove a bulb change, returning any deducted bulbs to stock.

    The ledger gets a positive ``correction`` movement explaining the
    bump (see ``reverse_bulb_change_stock``). Returns the flash message."""
    restored = reverse_bulb_change_stock(db, change, user)
    db.delete(change)
    db.commit()
    if restored:
        plural = "s" if restored != 1 else ""
        return f"Bulb change deleted — {restored} bulb{plural} returned to stock."
    return "Bulb change deleted (stock unchanged)."


def reverse_bulb_change_stock(
    db: Session, change: BulbChange, user: User, note: str | None = None
) -> int:
    """Return the bulbs a bulb change took off the ledger back to stock.

    No-op (returns 0) when the change never touched stock. Otherwise adds a
    positive ``correction`` movement explaining the bump and returns the
    quantity restored; the caller commits. The size is looked up by the
    stamped movement when possible, so the right stock is credited even if
    the change's size link moved on. ``note`` overrides the ledger note on
    the correction movement (defaults to a delete explanation)."""
    tagged = db.scalar(
        select(StockMovement).where(StockMovement.note == _movement_note(change.id))
    )
    if tagged is not None:
        size = db.get(FeederSize, tagged.feeder_size_id)
        quantity = abs(tagged.delta)
    elif bulb_change_deducted(db, change):
        size = change.bulb_size
        quantity = change.quantity
    else:
        return 0
    if size is None:
        return 0
    stock = size.stock
    if stock is None:
        # The deduction happened, so a stock row existed; be defensive in
        # case it was removed out from under us.
        stock = FeederStock(feeder_size_id=size.id)
        db.add(stock)
    stock.quantity += quantity
    stock.updated_at = utcnow()
    db.add(
        StockMovement(
            feeder_size_id=size.id,
            delta=quantity,
            reason="correction",
            feeding_id=None,
            user_id=user.id,
            note=f"bulb change #{change.id} deleted",
        )
    )
    return quantity
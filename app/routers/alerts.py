"""Alert center (M5).

Lists open alerts (plus recently resolved ones) with two actions:

- **Resolve** — the condition is gone (fed, restocked, HA back online).
- **Snooze** — postpone: for schedule alerts this advances the schedule's
  ``next_due_at`` by one period (same math as "mark done" minus the record)
  and resolves the alert; for non-schedule alerts it is a plain resolve
  (there is no date to push), so the template only offers it for schedules.
- **Restock** — for low-stock alerts, a restock-quantity screen replaces the
  plain resolve: submitting it applies the stock increase and (once stock is
  back above the threshold) resolves the alert in one commit.

"Run check now" invokes the same engine as the background APScheduler job
(``app.scheduler.run_check_now``) and reports what it found.
"""
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import scheduler
from ..config import get_settings
from ..auth import (
    FLASH_COOKIE,
    flash_redirect,
    get_all_keepers,
    get_current_user,
    get_flash,
    require_writer,
)
from ..database import get_db
from ..models import (
    Alert,
    Enclosure,
    FeederItem,
    FeederSize,
    FeederStock,
    HAEntityMapping,
    Reptile,
    Schedule,
    User,
    utcnow,
)
from ..scoping import can_edit, can_view, visible_ids
from ..timeutil import utc_to_local_date
from .feeders import _apply_adjustment, _get_size_or_none
from .schedules import _advance_due, parse_days_of_week

from ..jinja import templates  # shared env — see app/jinja.py

router = APIRouter()

RECENT_RESOLVED_LIMIT = 10


def _login_redirect() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


def _render(request: Request, template: str, context: dict):
    """Render a page and clear the one-shot flash cookie (same pattern as /profile)."""
    flash = get_flash(request)
    response = templates.TemplateResponse(request, template, {**context, "flash": flash})
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


def _alert_reference(db: Session, alert: Alert) -> tuple[str, int] | None:
    """Resolve an alert to the owned resource it points at.

    Returns ``(resource_type, resource_id)`` for the enclosure, reptile or
    feeder the alert is about, or ``None`` for global alerts (no reference,
    e.g. "Home Assistant offline") and when the referenced row has already
    been deleted — those stay visible to everyone.
    """
    if alert.reference_type is None or alert.reference_id is None:
        return None
    if alert.reference_type == "schedule":
        schedule = db.get(Schedule, alert.reference_id)
        if schedule is None:
            return None
        return schedule.target_type, schedule.target_id
    if alert.reference_type == "feeder_size":
        size = db.get(FeederSize, alert.reference_id)
        if size is None:
            return None
        return "feeder", size.feeder_item_id
    if alert.reference_type == "ha_entity_mapping":
        mapping = db.get(HAEntityMapping, alert.reference_id)
        if mapping is None:
            return None
        return "enclosure", mapping.enclosure_id
    # Unknown reference type: keep it in the view rather than dropping it.
    return None


def _alert_visible(
    db: Session,
    user: User,
    alert: Alert,
    ids: dict[str, set[int] | None],
) -> bool:
    """Whether ``alert`` should be shown to ``user`` given the visible-id sets."""
    ref = _alert_reference(db, alert)
    if ref is None:
        return True
    resource_type, resource_id = ref
    visible = ids.get(resource_type)
    if visible is None:
        return True
    return resource_id in visible


def _can_see_alert(db: Session, user: User, alert: Alert) -> bool:
    """Detail-level check for resolve/snooze (admins always pass)."""
    ref = _alert_reference(db, alert)
    if ref is None:
        return True
    model = {
        "reptile": Reptile,
        "enclosure": Enclosure,
        "feeder": FeederItem,
    }.get(ref[0])
    if model is None:
        return True
    resource = db.get(model, ref[1])
    if resource is None:
        return True
    return can_view(db, user, resource)


@router.get("/alerts")
def alerts_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    all_keepers: bool = Depends(get_all_keepers),
):
    if user is None:
        return _login_redirect()
    # Alerts follow their referenced resource: a schedule alert is visible
    # if the schedule's target is, a low-stock alert if the feeder item is,
    # a sensor alert if the mapped enclosure is. Global alerts (no
    # reference) are visible to everyone.
    ids = {
        "reptile": visible_ids(db, user, Reptile, "reptile", all_keepers),
        "enclosure": visible_ids(db, user, Enclosure, "enclosure", all_keepers),
        "feeder": visible_ids(db, user, FeederItem, "feeder", all_keepers),
    }
    open_rows = db.scalars(
        select(Alert).where(Alert.resolved_at.is_(None)).order_by(Alert.created_at.desc())
    ).all()
    open_alerts = [a for a in open_rows if _alert_visible(db, user, a, ids)]
    resolved_rows = db.scalars(
        select(Alert)
        .where(Alert.resolved_at.is_not(None))
        .order_by(Alert.resolved_at.desc())
        .limit(RECENT_RESOLVED_LIMIT)
    ).all()
    resolved_alerts = [a for a in resolved_rows if _alert_visible(db, user, a, ids)]
    # Which open alerts are schedule-based (only those offer snooze).
    schedule_ids = {
        a.reference_id for a in open_alerts if a.reference_type == "schedule"
    }
    schedules: dict[int, Schedule] = {}
    if schedule_ids:
        for s in db.scalars(select(Schedule).where(Schedule.id.in_(schedule_ids))):
            schedules[s.id] = s
    # Which open alerts offer the "restock" resolve: low-stock alerts whose
    # size still exists and the user can edit.
    can_restock: dict[int, bool] = {}
    for a in open_alerts:
        if a.kind != "low_stock" or a.reference_type != "feeder_size":
            continue
        size = _get_size_or_none(db, a.reference_id)
        can_restock[a.id] = size is not None and can_edit(db, user, size.item)
    return _render(
        request,
        "alerts.html",
        {
            "user": user,
            "settings": get_settings(),
            "open_alerts": open_alerts,
            "resolved_alerts": resolved_alerts,
            "schedules": schedules,
            "can_restock": can_restock,
            "can_all_keepers": user.role == "admin",
            "all_keepers": all_keepers,
        },
    )


@router.post("/alerts/{alert_id}/resolve")
def resolve_alert(
    alert_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    alert = db.get(Alert, alert_id)
    if alert is None or alert.resolved_at is not None:
        return flash_redirect("/alerts", "Alert already resolved or not found.")
    if not _can_see_alert(db, user, alert):
        return flash_redirect("/alerts", "Alert not found.")
    alert.resolved_at = utcnow()
    db.commit()
    return flash_redirect("/alerts", "Alert resolved.")


@router.post("/alerts/{alert_id}/silence")
def silence_alert(
    alert_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    enabled: str = Form("1"),
):
    """Silence or unsilence an alert (same toggle pattern as reptile notify).

    A silenced alert stays open on the dashboard and the alert page, but the
    scheduler skips its HA push fan-out while silenced. Low-stock alerts are
    room-wide, so the per-resource user mute does not apply to them — this is
    the only way to quiet one.
    """
    alert = db.get(Alert, alert_id)
    if alert is None or alert.resolved_at is not None:
        return flash_redirect("/alerts", "Alert already resolved or not found.")
    if not _can_see_alert(db, user, alert):
        return flash_redirect("/alerts", "Alert not found.")
    turning_on = enabled.strip().lower() in ("1", "on", "true", "yes")
    if alert.silenced != turning_on:
        alert.silenced = turning_on
        db.commit()
    flash = (
        "Alert silenced — it stays open but won't push."
        if turning_on
        else "Alert unsilenced."
    )
    return flash_redirect("/alerts", flash)


@router.post("/alerts/{alert_id}/snooze")
def snooze_alert(
    alert_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    alert = db.get(Alert, alert_id)
    if alert is None:
        return flash_redirect("/alerts", "Alert not found.")
    if not _can_see_alert(db, user, alert):
        return flash_redirect("/alerts", "Alert not found.")
    schedule = None
    if alert.reference_type == "schedule" and alert.reference_id is not None:
        schedule = db.get(Schedule, alert.reference_id)
        if schedule is not None and not schedule.is_active:
            # Paused schedules are intentionally untouched — just resolve.
            schedule = None
    if schedule is None:
        if alert.resolved_at is not None:
            return flash_redirect("/alerts", "Alert already resolved.")
        alert.resolved_at = utcnow()
        db.commit()
        return flash_redirect("/alerts", "Alert resolved.")
    # Push the due date one period out — same math as "mark done" without
    # logging a record (weekday restrictions included).
    schedule.next_due_at = _advance_due(
        schedule.next_due_at, schedule.period, schedule.unit,
        parse_days_of_week(schedule.days_of_week),
    )
    if alert.resolved_at is None:
        alert.resolved_at = utcnow()
    db.commit()
    return flash_redirect(
        "/alerts", f"Snoozed: next due {utc_to_local_date(schedule.next_due_at)}."
    )


@router.get("/alerts/{alert_id}/restock")
def alert_restock_form(
    request: Request,
    alert_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """Restock-quantity screen: resolving a low-stock alert by adding stock."""
    alert = db.get(Alert, alert_id)
    if (
        alert is None
        or alert.resolved_at is not None
        or alert.kind != "low_stock"
        or alert.reference_type != "feeder_size"
    ):
        return flash_redirect("/alerts", "Alert not found.")
    if not _can_see_alert(db, user, alert):
        return flash_redirect("/alerts", "Alert not found.")
    size = _get_size_or_none(db, alert.reference_id)
    if size is None:
        return flash_redirect(
            "/alerts", "That feeder size no longer exists — resolve the alert instead."
        )
    if not can_edit(db, user, size.item):
        return flash_redirect("/alerts", "You don't have permission to restock this item.")
    stock = size.stock
    # Suggested amount: top up to the max-stock target if set, else enough to
    # clear the low-stock state (mirrors _order_qty without a user override).
    suggested = 0
    if stock is not None:
        if stock.max_stock is not None:
            suggested = max(stock.max_stock - stock.quantity, 0)
        elif suggested <= 0:
            suggested = max(stock.low_stock_at - stock.quantity, 0)
    return _render(
        request,
        "alert_restock.html",
        {
            "user": user,
            "settings": get_settings(),
            "alert": alert,
            "size": size,
            "stock": stock,
            "suggested": suggested,
        },
    )


@router.post("/alerts/{alert_id}/restock")
def alert_restock(
    alert_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    quantity: str = Form(""),
    note: str = Form(""),
):
    alert = db.get(Alert, alert_id)
    if (
        alert is None
        or alert.resolved_at is not None
        or alert.kind != "low_stock"
        or alert.reference_type != "feeder_size"
    ):
        return flash_redirect("/alerts", "Alert not found.")
    if not _can_see_alert(db, user, alert):
        return flash_redirect("/alerts", "Alert not found.")
    size = _get_size_or_none(db, alert.reference_id)
    if size is None:
        return flash_redirect(
            "/alerts", "That feeder size no longer exists — resolve the alert instead."
        )
    if not can_edit(db, user, size.item):
        return flash_redirect("/alerts", "You don't have permission to restock this item.")
    stock = size.stock
    if stock is None:  # defensive; stock rows are created with each size
        stock = FeederStock(feeder_size_id=size.id)
        db.add(stock)
    try:
        quantity_int = int(quantity)
    except ValueError:
        return flash_redirect(f"/alerts/{alert_id}/restock", "Amount must be a whole number.")
    try:
        _apply_adjustment(db, size, stock, "restock", quantity_int, note.strip(), user)
    except ValueError as exc:
        return flash_redirect(f"/alerts/{alert_id}/restock", str(exc))
    db.commit()
    # _apply_adjustment resolves the low-stock alert the moment stock is
    # back above the threshold, so the alert closes in the same commit.
    return flash_redirect(
        "/alerts",
        f"{size.item.name} — {size.name}: restocked {quantity_int}, now {stock.quantity} in stock.",
    )


@router.post("/alerts/run-check")
def run_check(
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    summary = scheduler.run_check_now(db)
    message = (
        "Check complete: "
        f"{summary['overdue_schedules']} overdue schedule(s), "
        f"{summary['low_stock_sizes']} low stock item(s), "
        f"{summary['new_alerts']} new alert(s)."
    )
    return flash_redirect("/alerts", message)

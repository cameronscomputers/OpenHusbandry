"""Alert center (M5).

Lists open alerts (plus recently resolved ones) with two actions:

- **Resolve** — the condition is gone (fed, restocked, HA back online).
- **Snooze** — postpone: for schedule alerts this advances the schedule's
  ``next_due_at`` by one period (same math as "mark done" minus the record)
  and resolves the alert; for non-schedule alerts it is a plain resolve
  (there is no date to push), so the template only offers it for schedules.

"Run check now" invokes the same engine as the background APScheduler job
(``app.scheduler.run_check_now``) and reports what it found.
"""
from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import scheduler
from ..config import get_settings
from ..auth import (
    FLASH_COOKIE,
    flash_redirect,
    get_current_user,
    get_flash,
    require_writer,
)
from ..database import get_db
from ..models import Alert, Schedule, User, utcnow
from .schedules import _advance_due

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")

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


@router.get("/alerts")
def alerts_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if user is None:
        return _login_redirect()
    open_alerts = db.scalars(
        select(Alert).where(Alert.resolved_at.is_(None)).order_by(Alert.created_at.desc())
    ).all()
    resolved_alerts = db.scalars(
        select(Alert)
        .where(Alert.resolved_at.is_not(None))
        .order_by(Alert.resolved_at.desc())
        .limit(RECENT_RESOLVED_LIMIT)
    ).all()
    # Which open alerts are schedule-based (only those offer snooze).
    schedule_ids = {
        a.reference_id for a in open_alerts if a.reference_type == "schedule"
    }
    schedules: dict[int, Schedule] = {}
    if schedule_ids:
        for s in db.scalars(select(Schedule).where(Schedule.id.in_(schedule_ids))):
            schedules[s.id] = s
    return _render(
        request,
        "alerts.html",
        {
            "user": user,
            "settings": get_settings(),
            "open_alerts": open_alerts,
            "resolved_alerts": resolved_alerts,
            "schedules": schedules,
            "now_ts": utcnow(),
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
    alert.resolved_at = utcnow()
    db.commit()
    return flash_redirect("/alerts", "Alert resolved.")


@router.post("/alerts/{alert_id}/snooze")
def snooze_alert(
    alert_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    alert = db.get(Alert, alert_id)
    if alert is None:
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
    # logging a record.
    schedule.next_due_at = _advance_due(schedule.next_due_at, schedule.period, schedule.unit)
    if alert.resolved_at is None:
        alert.resolved_at = utcnow()
    db.commit()
    return flash_redirect(
        "/alerts", f"Snoozed: next due {schedule.next_due_at[:10]}."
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

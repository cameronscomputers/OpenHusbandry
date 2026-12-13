"""Recurring care schedules (M5).

Schedules are polymorphic (reptile or enclosure target) and repeat every
``period`` days/weeks/months from an ``anchor_date``. "Mark done" logs the
corresponding record and advances ``next_due_at`` in one transaction:

- ``feeding``  → a ``Feeding`` row (reptile targets) with the same atomic
  stock-deduction pattern as ``feedings.py``; enclosure targets have no
  single reptile to log against, so they record a run (and deduct stock if
  a feeder size is attached);
- ``cleaning`` → an ``Event`` (``cleaning``);
- ``supplement`` → an ``Event`` (``medication``);
- ``custom`` → an ``Event`` (``health_note``);
- ``weighing`` → a ``Weight`` row, via a small inline grams form on the
  list page (a one-click done can't capture the weight).

Every completed cycle writes a ``ScheduleRun`` (unique per due date) and
resolves the schedule's open ``overdue:schedule:<id>`` alert, if any.
"""
import calendar
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy import update as sa_update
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
from ..config import get_settings
from ..database import get_db
from ..models import (
    Alert,
    Enclosure,
    Event,
    FeederItem,
    FeederSize,
    FeederStock,
    Feeding,
    Reptile,
    ResourceShare,
    Schedule,
    ScheduleRun,
    StockMovement,
    User,
    Weight,
    utcnow,
)
from ..scoping import (
    can_manage,
    can_view,
    schedule_can_manage_definition,
    schedule_can_view,
    schedule_owner,
    schedule_visible_ids,
    scoped_edit_filter,
    scoped_filter,
    share_targets,
)
from ..timeutil import local_today, utc_to_local_date
from .feeders import _size_label

from ..jinja import templates  # shared env — see app/jinja.py

router = APIRouter()

KINDS = [
    ("feeding", "Feeding"),
    ("cleaning", "Cleaning"),
    ("water_change", "Water change"),
    ("supplement", "Supplement"),
    ("weighing", "Weighing"),
    ("custom", "Custom task"),
]
KIND_LABELS = dict(KINDS)
UNITS = ["day", "week", "month"]

# Non-feeding kinds log an Event for reptile targets; this is the stored
# event_type for each kind (the events CHECK constraint has no 'feeding').
KIND_EVENT_TYPE = {
    "cleaning": "cleaning",
    "water_change": "water_change",
    "supplement": "medication",
    "custom": "health_note",
}


def _login_redirect() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


def _render(request: Request, template: str, context: dict):
    """Render a page and clear the one-shot flash cookie (same pattern as /profile)."""
    flash = get_flash(request)
    response = templates.TemplateResponse(request, template, {**context, "flash": flash})
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


# ---------- Date math (all UTC) ----------


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _add_period(day: date, period: int, unit: str) -> date:
    """Advance a calendar date by ``period`` units (months are clamped)."""
    if unit == "day":
        return day + timedelta(days=period)
    if unit == "week":
        return day + timedelta(weeks=period)
    total = day.month - 1 + period
    year, month = day.year + total // 12, total % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _initial_due(anchor: str, period: int, unit: str) -> str:
    """First due occurrence: one full period past the anchor date.

    The anchor marks where the cycle starts (the day the reptile arrived,
    the day the task was last done), so the first due lands one period
    later — consistent with ``_advance_due``. An anchor far enough in the
    past makes the schedule overdue the moment it's created.
    """
    anchor_d = date.fromisoformat(anchor)
    due_d = _add_period(anchor_d, period, unit)
    return _fmt(datetime(due_d.year, due_d.month, due_d.day, tzinfo=timezone.utc))


def _advance_due(current_due: str, period: int, unit: str) -> str:
    """Next occurrence after the completed due date, rolled past ``now``.

    A schedule that was several periods overdue doesn't re-alert immediately
    after being marked done: keep stepping by ``period`` until the result is
    in the future.
    """
    due_day = _parse(current_due).date()
    now = datetime.now(timezone.utc)
    nxt = _add_period(due_day, period, unit)
    while datetime(nxt.year, nxt.month, nxt.day, tzinfo=timezone.utc) < now:
        nxt = _add_period(nxt, period, unit)
    return _fmt(datetime(nxt.year, nxt.month, nxt.day, tzinfo=timezone.utc))


# ---------- Target + list helpers ----------


def _target_label(target_type: str, target_id: int, reptiles: dict, enclosures: dict) -> str:
    if target_type == "reptile":
        return reptiles.get(target_id, "Unknown reptile")
    return enclosures.get(target_id, "Unknown enclosure")


def purge_schedules_for(db: Session, target_type: str, target_ids: list[int]) -> int:
    """Delete schedules whose target (reptile or enclosure) is being deleted.

    Schedule targets are polymorphic ids with no foreign key, so deleting a
    reptile or enclosure would otherwise leave schedules behind that render
    as "Unknown reptile/enclosure" and keep alerting. Schedule runs go with
    the schedules via their FK cascade; share rows are dropped and open
    alerts are resolved here, mirroring the single-schedule delete route.
    Returns the number of schedules removed.
    """
    ids = list(target_ids)
    if not ids:
        return 0
    schedule_ids = list(
        db.scalars(
            select(Schedule.id).where(
                Schedule.target_type == target_type,
                Schedule.target_id.in_(ids),
            )
        )
    )
    if not schedule_ids:
        return 0
    db.execute(
        sa_delete(ResourceShare).where(
            ResourceShare.resource_type == "schedule",
            ResourceShare.resource_id.in_(schedule_ids),
        )
    )
    db.execute(
        sa_update(Alert)
        .where(
            Alert.reference_type == "schedule",
            Alert.reference_id.in_(schedule_ids),
            Alert.resolved_at.is_(None),
        )
        .values(resolved_at=utcnow())
    )
    db.execute(sa_delete(Schedule).where(Schedule.id.in_(schedule_ids)))
    return len(schedule_ids)


def _resolve_overdue_alert(db: Session, schedule: Schedule) -> None:
    """Mark the schedule's open overdue alert resolved, if one exists."""
    alert = db.scalar(
        select(Alert).where(
            Alert.dedupe_key == f"overdue:schedule:{schedule.id}",
            Alert.resolved_at.is_(None),
        )
    )
    if alert is not None:
        alert.resolved_at = utcnow()


def _finish_cycle(db: Session, schedule: Schedule, user: User, record: object,
                  record_id: int | None, record_kind: str | None, message: str) -> RedirectResponse:
    """Shared tail of the done routes: run row, advance, resolve alert, commit.

    Each completion closes the schedule's *current* due date and advances
    exactly one period (rolled past ``now`` by ``_advance_due`` when it was
    overdue). Completing a not-yet-due schedule is allowed and advances the
    same single step — completions never stack onto future dates, and the
    UNIQUE(schedule_id, due_date) run key makes a double completion impossible.
    """
    run = ScheduleRun(
        schedule_id=schedule.id,
        due_date=schedule.next_due_at[:10],
        feeding_id=record_id if record_kind == "feeding" else None,
        event_id=record_id if record_kind == "event" else None,
        created_at=utcnow(),
    )
    db.add(run)
    schedule.next_due_at = _advance_due(schedule.next_due_at, schedule.period, schedule.unit)
    _resolve_overdue_alert(db, schedule)
    try:
        db.commit()
    except IntegrityError:
        # UNIQUE(schedule_id, due_date): the cycle for this due date is already
        # recorded — e.g. a double-tap (or a same-millisecond weight collision).
        # Roll back everything, including the record row.
        db.rollback()
        return flash_redirect(
            "/schedules",
            f"Could not record that cycle for {schedule.next_due_at[:10]} — it may "
            "already be logged.",
        )
    return flash_redirect("/schedules", message)


def close_due_feeding_schedules(db: Session, reptile_id: int, feeding_id: int) -> int:
    """Close a reptile's currently-due feeding cycles after a feeding was
    logged outside the schedules page (the feeding form or the bulk page).

    A logged feeding satisfies every active feeding schedule targeting this
    reptile whose current due date is today or earlier (viewer-local — the
    same comparison the due/overdue badges use): each closed cycle gets a
    ``ScheduleRun`` linked to the feeding, ``next_due_at`` advances one
    period (rolled past ``now``), and any open ``overdue:schedule:<id>``
    alert resolves — the same bookkeeping ``_finish_cycle`` does for the
    done routes. Schedules not yet due keep their countdown: feeding early
    doesn't push a cycle back.

    Stages changes only — the caller's transaction commits or rolls back as
    a unit. Returns the number of schedules closed.
    """
    today = local_today()
    schedules = db.scalars(
        select(Schedule).where(
            Schedule.kind == "feeding",
            Schedule.target_type == "reptile",
            Schedule.target_id == reptile_id,
            Schedule.is_active.is_(True),
        )
    ).all()
    closed = 0
    for schedule in schedules:
        due_local = utc_to_local_date(schedule.next_due_at)
        if not due_local or due_local > today:
            continue  # not due yet — the countdown stands
        due_date = schedule.next_due_at[:10]
        # UNIQUE(schedule_id, due_date): a run for this due date may already
        # exist (e.g. a re-anchored schedule pointing back at a past date) —
        # advance the cycle without duplicating the run row.
        already_run = db.scalar(
            select(ScheduleRun.id).where(
                ScheduleRun.schedule_id == schedule.id,
                ScheduleRun.due_date == due_date,
            )
        )
        if already_run is None:
            db.add(
                ScheduleRun(
                    schedule_id=schedule.id,
                    due_date=due_date,
                    feeding_id=feeding_id,
                    created_at=utcnow(),
                )
            )
        schedule.next_due_at = _advance_due(schedule.next_due_at, schedule.period, schedule.unit)
        _resolve_overdue_alert(db, schedule)
        closed += 1
    return closed


def _share_context(db: Session, user: User, schedule: Schedule) -> dict:
    """Context for the share controls on a schedule card.

    Schedules have no owner of their own — the linked target's owner and
    admins manage shares; everyone who can see the schedule sees the
    current share list.
    """
    can = schedule_can_manage_definition(db, user, schedule)
    owner = schedule_owner(db, schedule)
    shares = (
        db.scalars(
            select(ResourceShare).where(
                ResourceShare.resource_type == "schedule",
                ResourceShare.resource_id == schedule.id,
            )
        ).all()
        if schedule_can_view(db, user, schedule)
        else []
    )
    manage = can and can_manage(user)
    return {
        "shares": shares,
        "other_users": (
            share_targets(db, user, owner, shares) if manage else []
        ),
        "can_manage_shares": manage,
        "owner_name": (owner.display_name or owner.email) if owner is not None else None,
    }


# ---------- List ----------


@router.get("/schedules")
def schedule_list(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    all_keepers: bool = Depends(get_all_keepers),
):
    if user is None:
        return _login_redirect()
    # A schedule is visible when its target reptile or enclosure is, or
    # when it's explicitly shared with the user.
    query = select(Schedule)
    visible = schedule_visible_ids(db, user, all_keepers)
    if visible is not None:
        query = query.where(Schedule.id.in_(visible or [-1]))
    schedules = db.scalars(query.order_by(Schedule.next_due_at.asc(), Schedule.id)).all()
    # Template-only overdue flag: due today is NOT overdue — it only becomes
    # overdue once local today is strictly after the due date (same rule and
    # guarded comparison as the scheduler's alert check).
    today = local_today()
    for s in schedules:
        due_local = utc_to_local_date(s.next_due_at)
        s.overdue = bool(due_local) and due_local < today
    visible_reptile_ids = {s.target_id for s in schedules if s.target_type == "reptile"}
    visible_enclosure_ids = {s.target_id for s in schedules if s.target_type == "enclosure"}
    reptiles = {
        r.id: r.name
        for r in db.scalars(select(Reptile).where(Reptile.id.in_(visible_reptile_ids or [-1]))).all()
    }
    enclosures = {
        e.id: e.name
        for e in db.scalars(select(Enclosure).where(Enclosure.id.in_(visible_enclosure_ids or [-1]))).all()
    }
    last_runs: dict[int, ScheduleRun] = {}
    for run in db.scalars(select(ScheduleRun).order_by(ScheduleRun.created_at.desc(), ScheduleRun.id.desc())).all():
        last_runs.setdefault(run.schedule_id, run)
    return _render(
        request,
        "schedules.html",
        {
            "user": user,
            "settings": get_settings(),
            "schedules": schedules,
            "reptile_names": reptiles,
            "enclosure_names": enclosures,
            "last_runs": last_runs,
            "kind_labels": KIND_LABELS,
            "quick_log_prefills": _quick_log_prefills(db, list(schedules), user, all_keepers),
            "quick_log_statuses": QUICK_LOG_STATUSES,
            "size_options": _size_options(db, user, all_keepers),
            "share_contexts": {s.id: _share_context(db, user, s) for s in schedules},
            "can_all_keepers": user.role == "admin",
            "all_keepers": all_keepers,
        },
    )


# ---------- Create ----------


def _target_options(db: Session, user: User, all_keepers: bool = False):
    """Selectable targets for the create/edit forms.

    Only the target's owner (or an admin) may manage a schedule's
    definition, so keepers only see targets they own; admins see everything
    scoped to them."""
    if user.role == "admin":
        reptile_scope = scoped_filter(Reptile, user, db, "reptile", all_keepers)
        query = select(Reptile).where(Reptile.status == "active").order_by(Reptile.name)
        if reptile_scope is not None:
            query = query.where(reptile_scope)
        reptiles = [(r.id, r.name) for r in db.scalars(query).all()]
        enclosure_scope = scoped_filter(Enclosure, user, db, "enclosure", all_keepers)
        query = select(Enclosure).order_by(Enclosure.name)
        if enclosure_scope is not None:
            query = query.where(enclosure_scope)
        enclosures = [(e.id, e.name) for e in db.scalars(query).all()]
        return reptiles, enclosures
    reptiles = [
        (r.id, r.name)
        for r in db.scalars(
            select(Reptile)
            .where(Reptile.status == "active", Reptile.owner_id == user.id)
            .order_by(Reptile.name)
        ).all()
    ]
    enclosures = [
        (e.id, e.name)
        for e in db.scalars(
            select(Enclosure).where(Enclosure.owner_id == user.id).order_by(Enclosure.name)
        ).all()
    ]
    return reptiles, enclosures


def _size_options(
    db: Session, user: User | None = None, all_keepers: bool = False
) -> list[tuple[int, str]]:
    """Feeder-size choices, limited to feeders the user owns or has an
    ``edit`` share on (``user=None`` = unscoped, e.g. read-only contexts).
    Archived feeders and sizes are excluded — they're out of active rotation."""
    query = (
        select(FeederSize)
        .join(FeederItem, FeederSize.feeder_item_id == FeederItem.id)
        .where(FeederItem.is_archived.is_(False), FeederSize.is_archived.is_(False))
        .order_by(FeederSize.feeder_item_id, FeederSize.sort_order, FeederSize.name)
    )
    if user is not None:
        feeder_scope = scoped_edit_filter(FeederItem, user, db, "feeder", all_keepers)
        if feeder_scope is not None:
            query = query.where(FeederSize.feeder_item_id.in_(select(FeederItem.id).where(feeder_scope)))
    sizes = db.scalars(query).all()
    return [(s.id, _size_label(s)) for s in sizes]


# The quick-log feeding form offers a third status the full feeding form
# doesn't: "regurgitated" (widened the feedings CHECK constraint in 0011).
QUICK_LOG_STATUSES = ["accepted", "refused", "regurgitated"]


def _quick_log_prefills(
    db: Session, schedules: list[Schedule], user: User | None = None, all_keepers: bool = False
) -> dict[int, dict]:
    """Prefill data for the quick-log feeding forms.

    Size defaults to the target reptile's last logged feeding, then the
    schedule's attached size, then the first size in the list. Quantity
    defaults to the last quantity or 1. Status always starts at
    "accepted" with "deduct from stock" checked. The size list is limited
    to feeders the user owns or has an ``edit`` share on.
    """
    sizes = _size_options(db, user, all_keepers)
    valid_ids = {sid for sid, _ in sizes}
    feeding_targets = {
        s.target_id for s in schedules if s.kind == "feeding" and s.target_type == "reptile"
    }
    last_by_reptile: dict[int, Feeding] = {}
    if feeding_targets:
        for f in db.scalars(select(Feeding).where(Feeding.reptile_id.in_(feeding_targets))).all():
            current = last_by_reptile.get(f.reptile_id)
            if current is None or (f.fed_at, f.id) >= (current.fed_at, current.id):
                last_by_reptile[f.reptile_id] = f
    prefills: dict[int, dict] = {}
    for s in schedules:
        if s.kind != "feeding":
            continue
        last = last_by_reptile.get(s.target_id) if s.target_type == "reptile" else None
        size_id = None
        if last is not None and last.feeder_size_id in valid_ids:
            size_id = last.feeder_size_id
        elif s.feeder_size_id in valid_ids:
            size_id = s.feeder_size_id
        elif sizes:
            size_id = sizes[0][0]
        prefills[s.id] = {
            "size_id": size_id,
            "count": (last.count if last is not None and last.count else 1),
            "accepted": "accepted",
            "deduct": True,
        }
    return prefills


@router.get("/schedules/new")
def schedule_new(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    all_keepers: bool = Depends(get_all_keepers),
):
    if user is None:
        return _login_redirect()
    reptiles, enclosures = _target_options(db, user, all_keepers)
    return _render(
        request,
        "schedules_form.html",
        {
            "user": user,
            "settings": get_settings(),
            "kinds": KINDS,
            "units": UNITS,
            "reptiles": reptiles,
            "enclosures": enclosures,
            "sizes": _size_options(db, user, all_keepers),
            "today": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "error": None,
            "can_all_keepers": user.role == "admin",
            "all_keepers": all_keepers,
            "schedule": None,
            "form_title": "New schedule",
            "form_action": "/schedules",
            "submit_label": "Create schedule",
        },
    )


@router.get("/schedules/{schedule_id}/edit")
def schedule_edit_form(
    schedule_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    all_keepers: bool = Depends(get_all_keepers),
):
    """Prefilled edit form — unlike the done routes, paused schedules are
    editable here (resume first isn't required to fix a typo). Gated to
    the linked target's owner and admins: shared keepers can only mark
    tasks done."""
    if user is None:
        return _login_redirect()
    schedule = db.get(Schedule, schedule_id)
    if schedule is None:
        return flash_redirect("/schedules", "Schedule not found.")
    if not schedule_can_manage_definition(db, user, schedule):
        return flash_redirect("/schedules", "Schedule not found.")
    target = _target_resource(db, schedule)
    if target is None:
        return flash_redirect("/schedules", "Schedule not found.")
    reptiles, enclosures = _target_options(db, user, all_keepers)
    sizes = _size_options(db, user, all_keepers)
    # Keep the current selection visible even when it's outside the option
    # lists (e.g. an inactive reptile, or a feeder the user can't edit) so
    # saving doesn't silently drop it.
    if schedule.target_type == "reptile":
        if all(rid != schedule.target_id for rid, _ in reptiles):
            reptiles.append((schedule.target_id, target.name))
    elif all(eid != schedule.target_id for eid, _ in enclosures):
        enclosures.append((schedule.target_id, target.name))
    if schedule.feeder_size_id is not None and all(
        sid != schedule.feeder_size_id for sid, _ in sizes
    ):
        fs = db.get(FeederSize, schedule.feeder_size_id)
        if fs is not None:
            sizes.append((fs.id, f"{fs.item.name} — {fs.name}"))
    return _render(
        request,
        "schedules_form.html",
        {
            "user": user,
            "settings": get_settings(),
            "kinds": KINDS,
            "units": UNITS,
            "reptiles": reptiles,
            "enclosures": enclosures,
            "sizes": sizes,
            "today": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "error": None,
            "can_all_keepers": user.role == "admin",
            "all_keepers": all_keepers,
            "schedule": schedule,
            "form_title": f"Edit schedule — {schedule.name}",
            "form_action": f"/schedules/{schedule.id}/edit",
            "submit_label": "Save changes",
        },
    )


@router.post("/schedules")
def schedule_create(
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    target_type: str = Form("reptile"),
    target_id: str = Form(""),
    kind: str = Form("feeding"),
    period: str = Form("1"),
    unit: str = Form("day"),
    anchor_date: str = Form(""),
    name: str = Form(""),
    feeder_size_id: str = Form(""),
    is_active: str = Form("on"),
):
    if target_type not in ("reptile", "enclosure"):
        target_type = "reptile"
    if kind not in KIND_LABELS:
        kind = "feeding"
    if unit not in UNITS:
        unit = "day"
    try:
        period_int = int(period)
    except ValueError:
        return flash_redirect("/schedules/new", "Period must be a whole number.")
    if period_int <= 0:
        return flash_redirect("/schedules/new", "Period must be at least 1.")
    try:
        date.fromisoformat(anchor_date.strip())
    except ValueError:
        return flash_redirect("/schedules/new", "Pick an anchor date.")
    target_id_int = int(target_id) if target_id.strip() else None
    if target_id_int is None:
        return flash_redirect("/schedules/new", "Choose a target.")
    target = (
        db.get(Reptile, target_id_int)
        if target_type == "reptile"
        else db.get(Enclosure, target_id_int)
    )
    if target is None:
        label = "Reptile" if target_type == "reptile" else "Enclosure"
        return flash_redirect("/schedules/new", f"{label} not found.")
    # Only the target's owner (or an admin) may create a schedule for it —
    # a shared keeper could never edit or delete the definition afterwards.
    if user.role != "admin" and target.owner_id != user.id:
        return flash_redirect("/schedules/new", "You don't have access to that target.")

    size: FeederSize | None = None
    size_id = int(feeder_size_id) if feeder_size_id.strip() else None
    if size_id is not None:
        size = db.get(FeederSize, size_id)
        if size is None:
            return flash_redirect("/schedules/new", "Feeder size not found.")

    label = KIND_LABELS[kind].lower()
    name_str = name.strip() or f"Every {period_int} {unit if unit == 'day' else unit + 's'} — {label}"
    schedule = Schedule(
        target_type=target_type,
        target_id=target_id_int,
        name=name_str,
        kind=kind,
        period=period_int,
        unit=unit,
        anchor_date=anchor_date.strip(),
        next_due_at=_initial_due(anchor_date.strip(), period_int, unit),
        feeder_size_id=size.id if size else None,
        is_active=is_active.strip() in ("on", "1", "true", "yes"),
        created_at=utcnow(),
    )
    db.add(schedule)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect("/schedules/new", "Could not create the schedule — check the details.")
    return flash_redirect(
        "/schedules", f"Schedule created: {schedule.name} (next due {schedule.next_due_at[:10]})."
    )


@router.post("/schedules/{schedule_id}/edit")
def schedule_edit(
    schedule_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    target_type: str = Form("reptile"),
    target_id: str = Form(""),
    kind: str = Form("feeding"),
    period: str = Form("1"),
    unit: str = Form("day"),
    anchor_date: str = Form(""),
    name: str = Form(""),
    feeder_size_id: str = Form(""),
    is_active: str = Form("on"),
):
    """Update a schedule's settings. Changing the anchor, period, or unit
    re-anchors ``next_due_at`` to anchor + period — past work stays recorded
    in the run history, and the overdue alert re-raises on the next check if
    the new due date has already passed. Gated to the linked target's owner
    and admins only."""
    schedule = db.get(Schedule, schedule_id)
    if schedule is None:
        return flash_redirect("/schedules", "Schedule not found.")
    if not schedule_can_manage_definition(db, user, schedule):
        return flash_redirect("/schedules", "Schedule not found.")
    if target_type not in ("reptile", "enclosure"):
        target_type = "reptile"
    if kind not in KIND_LABELS:
        kind = "feeding"
    if unit not in UNITS:
        unit = "day"
    try:
        period_int = int(period)
    except ValueError:
        return flash_redirect(f"/schedules/{schedule_id}/edit", "Period must be a whole number.")
    if period_int <= 0:
        return flash_redirect(f"/schedules/{schedule_id}/edit", "Period must be at least 1.")
    try:
        date.fromisoformat(anchor_date.strip())
    except ValueError:
        return flash_redirect(f"/schedules/{schedule_id}/edit", "Pick an anchor date.")
    target_id_int = int(target_id) if target_id.strip() else None
    if target_id_int is None:
        return flash_redirect(f"/schedules/{schedule_id}/edit", "Choose a target.")
    new_target = (
        db.get(Reptile, target_id_int)
        if target_type == "reptile"
        else db.get(Enclosure, target_id_int)
    )
    if new_target is None:
        label = "Reptile" if target_type == "reptile" else "Enclosure"
        return flash_redirect(f"/schedules/{schedule_id}/edit", f"{label} not found.")
    if not can_view(db, user, new_target):
        return flash_redirect(f"/schedules/{schedule_id}/edit", "You don't have access to that target.")

    size: FeederSize | None = None
    size_id = int(feeder_size_id) if feeder_size_id.strip() else None
    if size_id is not None:
        size = db.get(FeederSize, size_id)
        if size is None:
            return flash_redirect(f"/schedules/{schedule_id}/edit", "Feeder size not found.")

    schedule.target_type = target_type
    schedule.target_id = target_id_int
    schedule.kind = kind
    schedule.period = period_int
    schedule.unit = unit
    schedule.anchor_date = anchor_date.strip()
    schedule.next_due_at = _initial_due(anchor_date.strip(), period_int, unit)
    schedule.feeder_size_id = size.id if size else None
    schedule.is_active = is_active.strip() in ("on", "1", "true", "yes")
    name_str = name.strip()
    if name_str:
        schedule.name = name_str
    db.commit()
    return flash_redirect("/schedules", f"Schedule updated: {schedule.name}.")


# ---------- Mark done ----------


def _target_resource(db: Session, schedule: Schedule):
    """The reptile or enclosure a schedule points at (or None if gone)."""
    if schedule.target_type == "reptile":
        return db.get(Reptile, schedule.target_id)
    return db.get(Enclosure, schedule.target_id)


def _load_schedule(
    db: Session, user: User, schedule_id: int
) -> tuple[Schedule | None, RedirectResponse | None]:
    """Load a schedule for marking done: any user who can *see* the
    schedule (owner, target-shared, or explicitly shared) may complete
    its cycles."""
    schedule = db.get(Schedule, schedule_id)
    if schedule is None:
        return None, flash_redirect("/schedules", "Schedule not found.")
    if not schedule_can_view(db, user, schedule):
        return None, flash_redirect("/schedules", "Schedule not found.")
    if not schedule.is_active:
        return None, flash_redirect("/schedules", "That schedule is paused — resume it first.")
    return schedule, None


@router.post("/schedules/{schedule_id}/done")
def schedule_done(
    schedule_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """One-click done for feeding/cleaning/supplement/custom schedules."""
    schedule, err = _load_schedule(db, user, schedule_id)
    if err is not None:
        return err
    if schedule.kind == "weighing":
        # Weighing needs a weight value — use the inline grams form instead.
        return flash_redirect("/schedules", "Use the weight form on that schedule to log the weigh-in.")
    if schedule.kind == "feeding" and schedule.target_type == "reptile":
        # Feeding needs size/quantity/status — use the quick-log form instead.
        return flash_redirect(
            "/schedules", "Use the feeding form on that schedule to log the feeding."
        )

    now = utcnow()
    message = ""
    record: object = None
    record_id: int | None = None
    record_kind: str | None = None

    if schedule.kind == "feeding":
        # Enclosure target: no single reptile to log a Feeding against.
        if schedule.feeder_size_id is not None:
            size = schedule.feeder_size
            # Untracked consumables and archived feeders have no live stock to
            # deduct — record the cycle without touching the ledger.
            if size is not None and size.item.track_inventory and not size.item.is_archived:
                stock = size.stock
                if stock is None:
                    stock = FeederStock(feeder_size_id=size.id)
                    db.add(stock)
                if stock.quantity < 1:
                    db.rollback()
                    return flash_redirect(
                        "/schedules",
                        f"Out of stock for {size.item.name} — {size.name}; restock first.",
                    )
                stock.quantity -= 1
                stock.updated_at = now
                db.add(
                    StockMovement(
                        feeder_size_id=size.id,
                        delta=-1,
                        reason="feeding",
                        feeding_id=None,
                        user_id=user.id,
                    )
                )
        message = "Enclosure feeding cycle recorded (no reptile feeding entry)."
    else:
        event_type = KIND_EVENT_TYPE[schedule.kind]
        if schedule.target_type == "reptile":
            reptile = db.get(Reptile, schedule.target_id)
            event = Event(
                reptile_id=reptile.id if reptile else schedule.target_id,
                event_type=event_type,
                occurred_at=now,
                notes=f"Scheduled task (marked done from schedules): {schedule.name}",
                user_id=user.id,
            )
            db.add(event)
            db.flush()
            record, record_id, record_kind = event, event.id, "event"
            message = f"{KIND_LABELS[schedule.kind]} logged."
        else:
            message = "Enclosure task recorded (no reptile event entry)."

    return _finish_cycle(db, schedule, user, record, record_id, record_kind, message)


@router.post("/schedules/{schedule_id}/done-weighing")
def schedule_done_weighing(
    schedule_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    grams: str = Form(""),
    notes: str = Form(""),
):
    """Weighing schedules: capture the weight, then finish the cycle."""
    schedule, err = _load_schedule(db, user, schedule_id)
    if err is not None:
        return err
    if schedule.kind != "weighing":
        return flash_redirect("/schedules", "That schedule doesn't take a weight.")
    if schedule.target_type != "reptile":
        # Enclosure weighing: nothing to weigh — record the run only.
        return _finish_cycle(db, schedule, user, None, None, None, "Enclosure weighing cycle recorded.")
    try:
        grams_float = float(grams)
    except ValueError:
        return flash_redirect("/schedules", "Grams must be a number.")
    if grams_float <= 0:
        return flash_redirect("/schedules", "Grams must be greater than zero.")
    now = utcnow()
    weight = Weight(
        reptile_id=schedule.target_id,
        grams=grams_float,
        weighed_at=now,
        notes=notes.strip() or None,
        user_id=user.id,
    )
    db.add(weight)
    db.flush()
    return _finish_cycle(
        db,
        schedule,
        user,
        weight,
        weight.id,
        None,
        f"Weighed at {grams_float:g} g.",
    )


@router.post("/schedules/{schedule_id}/done-feeding")
def schedule_done_feeding(
    schedule_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    feeder_size_id: str = Form(""),
    count: str = Form("1"),
    accepted: str = Form("accepted"),
    deduct_stock: str = Form(""),
):
    """Quick-log feeding form: log the Feeding row (deducting stock when
    checked), then finish the schedule cycle — all in one transaction."""
    schedule, err = _load_schedule(db, user, schedule_id)
    if err is not None:
        return err
    if schedule.kind != "feeding":
        return flash_redirect("/schedules", "That schedule isn't a feeding.")
    if schedule.target_type != "reptile":
        # Enclosure feedings have no single reptile to log a Feeding against;
        # the one-click done handles their stock deduction.
        return flash_redirect("/schedules", "Use the done button for that enclosure feeding.")
    reptile = db.get(Reptile, schedule.target_id)
    if reptile is None:
        return flash_redirect("/schedules", "The reptile for that schedule is gone.")

    if accepted not in QUICK_LOG_STATUSES:
        accepted = "accepted"
    try:
        count_int = int(count)
    except ValueError:
        return flash_redirect("/schedules", "Quantity must be a whole number.")
    if count_int <= 0:
        return flash_redirect("/schedules", "Quantity must be at least 1.")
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
            return flash_redirect("/schedules", "Feeder size not found.")

    # Explicit checkbox wins: present with a truthy value → deduct; absent → no.
    should_deduct = deduct_stock.strip().lower() in ("on", "1", "true", "yes")
    if should_deduct and size is None:
        should_deduct = False
    # Untracked consumables have no stock count to deduct — ignore the flag.
    if should_deduct and size is not None and not size.item.track_inventory:
        should_deduct = False

    now = utcnow()
    feeding = Feeding(
        reptile_id=reptile.id,
        feeder_size_id=size.id if size else None,
        count=count_int,
        accepted=accepted,
        feed_type=None,
        notes="Scheduled feeding (quick log from schedules).",
        user_id=user.id,
        fed_at=now,
    )
    db.add(feeding)
    db.flush()  # get feeding.id for the ledger link, still uncommitted
    if should_deduct and size is not None:
        stock = size.stock
        if stock is None:
            stock = FeederStock(feeder_size_id=size.id)
            db.add(stock)
        if stock.quantity < count_int:
            db.rollback()
            return flash_redirect(
                "/schedules",
                f"Only {stock.quantity} of {size.item.name} — {size.name} in stock, "
                f"can't deduct {count_int}. Restock or correct first, or uncheck "
                f"'deduct from stock' and log without deducting.",
            )
        stock.quantity -= count_int
        stock.updated_at = now
        db.add(
            StockMovement(
                feeder_size_id=size.id,
                delta=-count_int,
                reason="feeding",
                feeding_id=feeding.id,
                user_id=user.id,
            )
        )
    return _finish_cycle(
        db,
        schedule,
        user,
        feeding,
        feeding.id,
        "feeding",
        f"Feeding logged for {reptile.name} ({accepted}).",
    )


# ---------- Pause / resume / delete ----------


@router.post("/schedules/{schedule_id}/toggle")
def schedule_toggle(
    schedule_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    """Pause a schedule, or resume a paused one. Gated to the linked
    target's owner and admins only."""
    schedule = db.get(Schedule, schedule_id)
    if schedule is None:
        return flash_redirect("/schedules", "Schedule not found.")
    if not schedule_can_manage_definition(db, user, schedule):
        return flash_redirect("/schedules", "Schedule not found.")
    schedule.is_active = not schedule.is_active
    db.commit()
    state = "resumed" if schedule.is_active else "paused"
    return flash_redirect("/schedules", f"{schedule.name} {state}.")


@router.post("/schedules/{schedule_id}/delete")
def schedule_delete(
    schedule_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    schedule = db.get(Schedule, schedule_id)
    if schedule is None:
        return flash_redirect("/schedules", "Schedule not found.")
    if not schedule_can_manage_definition(db, user, schedule):
        return flash_redirect("/schedules", "Schedule not found.")
    name = schedule.name
    db.execute(
        sa_delete(ResourceShare).where(
            ResourceShare.resource_type == "schedule",
            ResourceShare.resource_id == schedule.id,
        )
    )
    db.delete(schedule)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect("/schedules", "Could not delete the schedule.")
    return flash_redirect("/schedules", f"Schedule deleted: {name}.")


# ---------- Sharing ----------


@router.post("/schedules/{schedule_id}/share")
def schedule_share(
    schedule_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    user_id: int = Form(...),
    permission: str = Form("view"),
):
    """Share a schedule with another user. Gated to the linked target's
    owner and admins — a share grants *visibility* (and task completion);
    it never grants definition editing."""
    if user is None:
        return _login_redirect()
    if permission not in ("view", "edit"):
        permission = "view"
    schedule = db.get(Schedule, schedule_id)
    if schedule is None or not schedule_can_view(db, user, schedule):
        return flash_redirect("/schedules", "Schedule not found.")
    if not schedule_can_manage_definition(db, user, schedule):
        return flash_redirect(
            "/schedules", "Only the owner or an admin can manage shares."
        )
    target = db.get(User, user_id)
    if target is None:
        return flash_redirect("/schedules", "Unknown user.")
    owner = schedule_owner(db, schedule)
    if owner is not None and target.id == owner.id:
        return flash_redirect(
            "/schedules",
            f"{target.display_name or target.email} already owns this schedule.",
        )
    existing = db.scalar(
        select(ResourceShare).where(
            ResourceShare.resource_type == "schedule",
            ResourceShare.resource_id == schedule.id,
            ResourceShare.shared_with_user_id == user_id,
        )
    )
    if existing:
        existing.permission = permission
        message = f"Updated share: {target.display_name or target.email} can now {permission} this schedule."
    else:
        db.add(
            ResourceShare(
                resource_type="schedule",
                resource_id=schedule.id,
                shared_with_user_id=user_id,
                permission=permission,
            )
        )
        message = f"Shared with {target.display_name or target.email} ({permission})."
    db.commit()
    return flash_redirect("/schedules", message)


@router.post("/schedules/{schedule_id}/unshare")
def schedule_unshare(
    schedule_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    user_id: int = Form(...),
):
    if user is None:
        return _login_redirect()
    schedule = db.get(Schedule, schedule_id)
    if schedule is None or not schedule_can_view(db, user, schedule):
        return flash_redirect("/schedules", "Schedule not found.")
    if not schedule_can_manage_definition(db, user, schedule):
        return flash_redirect(
            "/schedules", "Only the owner or an admin can manage shares."
        )
    share = db.scalar(
        select(ResourceShare).where(
            ResourceShare.resource_type == "schedule",
            ResourceShare.resource_id == schedule.id,
            ResourceShare.shared_with_user_id == user_id,
        )
    )
    if share is not None:
        db.delete(share)
        db.commit()
        message = "Share removed."
    else:
        message = "No share to remove."
    return flash_redirect("/schedules", message)

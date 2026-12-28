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
from sqlalchemy import func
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
from ..timeutil import local_today, local_tz, utc_to_local_date
from .feeders import _size_label

from ..jinja import templates  # shared env — see app/jinja.py

router = APIRouter()

KINDS = [
    ("feeding", "Feeding"),
    ("cleaning", "Cleaning"),
    ("water_change", "Water change"),
    ("supplement", "Supplement"),
    ("weighing", "Weighing"),
    ("bulb_replacement", "Bulb replacement"),
    ("custom", "Custom task"),
]
KIND_LABELS = dict(KINDS)
UNITS = ["day", "week", "month"]


def _auto_schedule_name(period: int, unit: str, kind: str) -> str:
    """Default name for schedules created without one. A 1-period cycle reads
    "Every week — feeding", never "Every 1 weeks — feeding", and a 12-month
    cycle reads "Every year — feeding", never "Every 12 months — feeding"
    (the pre-fix generator pluralised even period 1; db_boot repairs stored
    rows)."""
    label = KIND_LABELS[kind].lower()
    if period == 1:
        return f"Every {unit} — {label}"
    if unit == "month" and period == 12:
        return f"Every year — {label}"
    return f"Every {period} {unit}s — {label}"

# Non-feeding kinds log an Event for reptile targets; this is the stored
# event_type for each kind (the events CHECK constraint has no 'feeding').
KIND_EVENT_TYPE = {
    "cleaning": "cleaning",
    "water_change": "water_change",
    "supplement": "medication",
    "custom": "health_note",
}


def _kind_target_mismatch(kind: str, target_type: str) -> str | None:
    """Why ``kind`` can't run against ``target_type`` (None = it can).

    Bulb replacement tracks an enclosure's bulbs; every other kind (feeding,
    cleaning, water change, supplement, weighing, custom) tracks a reptile —
    feeding its diet, the rest log reptile events. The form filters the kind
    options to match this rule — this is its server-side enforcement."""
    if kind == "bulb_replacement" and target_type != "enclosure":
        return (
            "Bulb replacement schedules track an enclosure — switch the "
            "target type to Enclosure, or pick another type of care."
        )
    if kind != "bulb_replacement" and target_type != "reptile":
        return (
            "Only bulb replacement schedules track an enclosure — switch the "
            "target type to Reptile, or pick Bulb replacement."
        )
    return None


def _size_matches_kind(size: FeederSize, kind: str) -> bool:
    """Whether ``size`` belongs to the consumable category ``kind`` uses:
    bulb replacement takes "Bulb"-category sizes, every other kind takes the
    rest (matched case-insensitively — legacy rows may be lowercase)."""
    category = (size.item.category if size.item is not None else "") or ""
    is_bulb = category.strip().lower() == "bulb"
    return is_bulb if kind == "bulb_replacement" else not is_bulb


def _login_redirect() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


def _render(request: Request, template: str, context: dict):
    """Render a page and clear the one-shot flash cookie (same pattern as /profile)."""
    flash = get_flash(request)
    response = templates.TemplateResponse(request, template, {**context, "flash": flash})
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


# ---------- Date math ----------
#
# ``next_due_at`` stores the due date's LOCAL MIDNIGHT as a UTC instant
# (e.g. Dec 13 in America/Toronto is stored as 2026-12-13T05:00:00.000Z),
# mirroring how the importer anchors date-only HP dates. Converting the
# value back to the viewer's timezone always lands on the intended calendar
# day, so ``fmt_date``, ``utc_to_local_date``, the overdue engine, and the
# dashboard's due-today query all agree — in any configured timezone.


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _due_instant(day: date) -> str:
    """A due calendar date as the app's UTC text: its local midnight
    expressed in UTC. Round-trips through ``utc_to_local_date`` back to
    ``day`` in the viewer's timezone."""
    local = datetime(day.year, day.month, day.day, tzinfo=local_tz())
    return _fmt(local.astimezone(timezone.utc))


def _due_day(ts: str) -> date:
    """The due calendar date of a stored ``next_due_at`` value. Because the
    value holds the due date's local midnight as a UTC instant, its local
    calendar date *is* the due date. Falls back to the raw UTC date if the
    value is somehow not round-trippable."""
    local = utc_to_local_date(ts)
    if local:
        return date.fromisoformat(local)
    return _parse(ts).date()


def _add_period(day: date, period: int, unit: str) -> date:
    """Advance a calendar date by ``period`` units (months are clamped)."""
    if unit == "day":
        return day + timedelta(days=period)
    if unit == "week":
        return day + timedelta(weeks=period)
    total = day.month - 1 + period
    year, month = day.year + total // 12, total % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def parse_days_of_week(values) -> frozenset[int] | None:
    """Normalize a days-of-week form submission into a set of ISO weekday
    numbers (0=Mon..6=Sun), or None when the schedule runs every day.

    Accepts repeated form values (``["0", "2", "4"]``) or a single
    comma-separated string; ``Schedule.days_of_week`` stores the CSV form.
    Invalid entries are ignored — an empty result means "every day".
    """
    if values is None:
        return None
    if isinstance(values, str):
        parts = values.split(",")
    else:
        parts = list(values)
    days = set()
    for part in parts:
        part = str(part).strip()
        if part.isdigit() and 0 <= int(part) <= 6:
            days.add(int(part))
    return frozenset(days) if days else None


_DAY_ABBRS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _run_label(start: int, end: int) -> str:
    """One consecutive run of weekdays as a label: single day, a two-day
    pair ("Sat, Sun"), or a compressed range ("Mon–Fri", three or more)."""
    if start == end:
        return _DAY_ABBRS[start]
    if end - start == 1:
        return f"{_DAY_ABBRS[start]}, {_DAY_ABBRS[end]}"
    return f"{_DAY_ABBRS[start]}–{_DAY_ABBRS[end]}"


def format_days_of_week(csv_value: str | None) -> str | None:
    """Format stored weekday CSV into a display label (``"0,2,4"`` →
    ``"Mon, Wed, Fri"``). Consecutive runs of three or more days compress
    (``"0,1,2,3,4"`` → ``"Mon–Fri"``). Returns None for no selection,
    which means "every day"."""
    days = parse_days_of_week(csv_value)
    if not days:
        return None
    ordered = sorted(days)
    parts: list[str] = []
    run_start = run_end = ordered[0]
    for d in ordered[1:]:
        if d == run_end + 1:
            run_end = d
            continue
        parts.append(_run_label(run_start, run_end))
        run_start = run_end = d
    parts.append(_run_label(run_start, run_end))
    return ", ".join(parts)


def _roll_to_allowed_day(day: date, days: frozenset[int] | None) -> date:
    """Roll a due date forward to the next allowed weekday.

    ``days`` is None (every day) or a set of ISO weekday numbers. The roll
    keeps the day itself eligible (a Monday due date stays Monday) and
    wraps at most a week, so a 7-day cycle can't drift further.
    """
    if not days:
        return day
    offset = 0
    while (day + timedelta(days=offset)).weekday() not in days:
        offset += 1
    return day + timedelta(days=offset)


def _initial_due(anchor: str, period: int, unit: str,
                 days: frozenset[int] | None = None) -> str:
    """First due occurrence: one full period past the anchor date, rolled
    forward to the next allowed weekday.

    The anchor marks where the cycle starts (the day the reptile arrived,
    the day the task was last done), so the first due lands one period
    later — consistent with ``_advance_due``. An anchor far enough in the
    past makes the schedule overdue the moment it's created.
    """
    anchor_d = date.fromisoformat(anchor)
    due_d = _roll_to_allowed_day(_add_period(anchor_d, period, unit), days)
    return _due_instant(due_d)


def _resolve_form_due(picked: str, date_mode: str, period: int, unit: str,
                      days: frozenset[int] | None) -> tuple[str, str]:
    """Resolve a schedule-form date into ``(anchor_date, next_due_at)``.

    ``date_mode`` says what the date the user picked means:

    - ``"first_due"`` (the default): the picked date IS the next due date,
      rolled forward to the next selected weekday. The stored anchor is
      back-derived one period earlier so the cycle still has a real start
      (and "Cycle starts" stays honest);
    - ``"last_done"``: the picked date is when the task was last completed —
      it becomes the anchor and the first due lands one period later.

    Returning the anchor alongside the due instant lets the create/edit
    routes store a consistent pair regardless of which mode was used.
    """
    picked_d = date.fromisoformat(picked)
    if date_mode == "last_done":
        anchor_d = picked_d
        due_d = _roll_to_allowed_day(_add_period(anchor_d, period, unit), days)
    else:
        due_d = _roll_to_allowed_day(picked_d, days)
        anchor_d = _add_period(due_d, -period, unit)
    return anchor_d.isoformat(), _due_instant(due_d)


def _next_selected_day(day: date, days: frozenset[int]) -> date:
    """The next selected weekday strictly after ``day`` (wraps within a
    week; ``days`` must be non-empty)."""
    for offset in range(1, 8):
        cand = day + timedelta(days=offset)
        if cand.weekday() in days:
            return cand
    return day + timedelta(days=7)  # unreachable — defensive


def _next_due_from(day: date, period: int, unit: str,
                   days: frozenset[int] | None = None) -> str:
    """Next due date after a cycle completed on ``day`` (viewer-local).

    When several weekdays are selected they *are* the occurrences: the next
    due is the next selected weekday strictly after ``day``, not a full
    period ahead — otherwise a weekly Sun+Tue schedule completed on Sunday
    would jump to the following Sunday and skip Tuesday entirely. For
    multi-weekday schedules the weekday set defines the cadence and the
    period is not applied.

    Single-weekday (or every-day) schedules advance by ``period``. A
    completion that lands several periods in the past (e.g. a backdated
    feeding) doesn't re-alert immediately: keep stepping (by ``period``, or
    to the next selected weekday) until the result is in the future. Each
    candidate lands on an allowed weekday (``days``).
    """
    now = datetime.now(timezone.utc)
    multi = bool(days) and len(days) > 1
    if multi:
        nxt = _next_selected_day(day, days)
    else:
        nxt = _roll_to_allowed_day(_add_period(day, period, unit), days)
    while datetime(nxt.year, nxt.month, nxt.day, tzinfo=local_tz()).astimezone(
        timezone.utc
    ) < now:
        if multi:
            nxt = _next_selected_day(nxt, days)
        else:
            nxt = _roll_to_allowed_day(_add_period(nxt, period, unit), days)
    return _due_instant(nxt)


def _advance_due(current_due: str, period: int, unit: str,
                 days: frozenset[int] | None = None) -> str:
    """Next occurrence after the stored due date (see ``_next_due_from``)."""
    return _next_due_from(_due_day(current_due), period, unit, days)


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


def _back_dest(back: str, schedule: Schedule) -> str:
    """Where a done/skip lands the user after acting: the page they were on.

    ``back`` is a hidden form field: "dashboard" → /, "enclosure" (enclosure
    targets only) → the target enclosure, anything else → /schedules.
    """
    if back == "dashboard":
        return "/"
    if back == "enclosure" and schedule.target_type == "enclosure":
        return f"/enclosures/{schedule.target_id}"
    return "/schedules"


def _finish_cycle(db: Session, schedule: Schedule, user: User, record: object,
                  record_id: int | None, record_kind: str | None, message: str,
                  completed_day: str | None = None,
                  dest: str = "/schedules") -> RedirectResponse:
    """Shared tail of the done routes: run row, advance, resolve alert, commit.

    Each completion closes the schedule's *current* due date and advances
    exactly one period (rolled past ``now`` by ``_advance_due`` when it was
    overdue). Completing a not-yet-due schedule is allowed and advances the
    same single step — completions never stack onto future dates, and the
    UNIQUE(schedule_id, due_date) run key makes a double completion impossible.

    ``completed_day`` (viewer-local) is set when the cycle is completed by a
    record that carries its own actual date — the quick-log feeding route,
    where the Feeding's ``fed_at`` is "now". The cycle is then re-anchored to
    that date and the next due is recomputed from it (``_next_due_from``),
    not from the old stored due date — same rule as
    ``close_due_feeding_schedules``.
    """
    due_local = utc_to_local_date(schedule.next_due_at)
    run = ScheduleRun(
        schedule_id=schedule.id,
        due_date=due_local or schedule.next_due_at[:10],
        feeding_id=record_id if record_kind == "feeding" else None,
        event_id=record_id if record_kind == "event" else None,
        created_at=utcnow(),
    )
    db.add(run)
    if completed_day is not None:
        schedule.anchor_date = completed_day
        schedule.next_due_at = _next_due_from(
            date.fromisoformat(completed_day), schedule.period, schedule.unit,
            parse_days_of_week(schedule.days_of_week),
        )
    else:
        schedule.next_due_at = _advance_due(
            schedule.next_due_at, schedule.period, schedule.unit,
            parse_days_of_week(schedule.days_of_week),
        )
    _resolve_overdue_alert(db, schedule)
    try:
        db.commit()
    except IntegrityError:
        # UNIQUE(schedule_id, due_date): the cycle for this due date is already
        # recorded — e.g. a double-tap (or a same-millisecond weight collision).
        # Roll back everything, including the record row.
        db.rollback()
        return flash_redirect(
            dest,
            f"Could not record that cycle for {due_local or schedule.next_due_at[:10]}"
            " — it may already be logged.",
        )
    return flash_redirect(dest, message)


def _skip_cycle(
    db: Session, schedule: Schedule, note: str, back: str
) -> RedirectResponse:
    """Close a cycle as *skipped*: run row (``skipped=1`` + optional note),
    advance the due date, resolve the overdue alert — the same bookkeeping
    as ``_finish_cycle`` minus the record row. Skipping never logs a
    Feeding/Event, so it works for every kind (including feeding and
    weighing, which the done routes refuse without their inline forms).

    ``back`` picks where the user lands after the skip so the page they acted
    on is the one they return to (see ``_back_dest``).
    """
    due_local = utc_to_local_date(schedule.next_due_at)
    run = ScheduleRun(
        schedule_id=schedule.id,
        due_date=due_local or schedule.next_due_at[:10],
        skipped=True,
        note=note.strip() or None,
        created_at=utcnow(),
    )
    db.add(run)
    schedule.next_due_at = _advance_due(
        schedule.next_due_at, schedule.period, schedule.unit,
        parse_days_of_week(schedule.days_of_week),
    )
    _resolve_overdue_alert(db, schedule)
    dest = _back_dest(back, schedule)
    try:
        db.commit()
    except IntegrityError:
        # UNIQUE(schedule_id, due_date): this due date is already recorded —
        # e.g. a double-tap, or the cycle was completed between page loads.
        db.rollback()
        return flash_redirect(
            dest,
            f"Could not skip that cycle for {due_local or schedule.next_due_at[:10]}"
            " — it may already be logged.",
        )
    return flash_redirect(dest, f"Skipped {schedule.name} (was due {due_local}).")


def close_due_feeding_schedules(db: Session, reptile_id: int, feeding: Feeding) -> int:
    """Advance a reptile's feeding schedules from the ACTUAL feeding date
    after a feeding was logged outside the schedules page (the feeding form
    or the bulk/quick-actions page).

    An accepted feeding re-anchors the reptile's feeding cycle to the day
    it actually happened: each active feeding schedule targeting this
    reptile gets ``anchor_date`` set to the feeding's local calendar date
    (``fed_at`` converted to the viewer's timezone), and ``next_due_at``
    recomputed one full period past that date — not past the old future due
    date — so a weekly schedule fed on Monday comes due the next Monday,
    and a multi-weekday schedule advances to the next selected weekday
    after the feeding date.

    A cycle whose current due date is today or earlier (viewer-local — the
    same comparison the due/overdue badges use) is also *closed*: it gets a
    ``ScheduleRun`` linked to the feeding, and any open
    ``overdue:schedule:<id>`` alert resolves — the same bookkeeping
    ``_finish_cycle`` does for the done routes. The next due is always
    recomputed from the actual feeding date, so feeding early simply
    restarts the cycle from the day the animal really ate (``_next_due_from``
    steps the result into the future even for backdated feedings).

    Refused feedings never advance anything: the refusal is still logged
    for the record, but the schedule stays due so the keeper sees the
    animal is awaiting a retry.

    Stages changes only — the caller's transaction commits or rolls back as
    a unit. Returns the number of schedules whose due cycle was *closed*
    (a run row landed on today-or-earlier); every active feeding schedule
    for the reptile is re-anchored regardless.
    """
    if feeding.accepted == "refused":
        return 0
    fed_local = utc_to_local_date(feeding.fed_at)
    if not fed_local:
        return 0
    fed_day = date.fromisoformat(fed_local)
    today = local_today()
    schedules = db.scalars(
        select(Schedule).where(
            Schedule.kind == "feeding",
            Schedule.target_type == "reptile",
            Schedule.target_id == reptile_id,
            Schedule.is_active.is_(True),
        )
    ).all()
    advanced = 0
    for schedule in schedules:
        due_local = utc_to_local_date(schedule.next_due_at)
        is_due = bool(due_local) and due_local <= today
        if is_due:
            advanced += 1
            # UNIQUE(schedule_id, due_date): a run for this due date may
            # already exist (e.g. a re-anchored schedule pointing back at a
            # past date) — close the cycle without duplicating the run row.
            already_run = db.scalar(
                select(ScheduleRun.id).where(
                    ScheduleRun.schedule_id == schedule.id,
                    ScheduleRun.due_date == due_local,
                )
            )
            if already_run is None:
                db.add(
                    ScheduleRun(
                        schedule_id=schedule.id,
                        due_date=due_local,
                        feeding_id=feeding.id,
                        created_at=utcnow(),
                    )
                )
        schedule.anchor_date = fed_local
        schedule.next_due_at = _next_due_from(
            fed_day, schedule.period, schedule.unit,
            parse_days_of_week(schedule.days_of_week),
        )
        _resolve_overdue_alert(db, schedule)
    return advanced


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
    q: str = "",
    kind: str = "",
    status: str = "all",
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
        # Display-only label for the weekday selection (None = every day).
        s.days_label = format_days_of_week(s.days_of_week)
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
    # Filters (GET params, same pattern as the reptiles list). The schedule
    # count is small, so kind/status/text filtering happens in Python after
    # the visibility scope and target names are resolved — the text search
    # covers the target label too, which a SQL-only filter couldn't reach.
    q_norm = q.strip().lower()
    if kind:
        schedules = [s for s in schedules if s.kind == kind]
    if status == "active":
        schedules = [s for s in schedules if s.is_active]
    elif status == "inactive":
        schedules = [s for s in schedules if not s.is_active]
    if q_norm:
        def _matches(s: Schedule) -> bool:
            if q_norm in s.name.lower():
                return True
            target_id = (
                reptiles.get(s.target_id) if s.target_type == "reptile"
                else enclosures.get(s.target_id)
            )
            return bool(target_id) and q_norm in target_id.lower()
        schedules = [s for s in schedules if _matches(s)]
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
            "size_options": _size_options(db, user, all_keepers, exclude_category="Bulb"),
            "share_contexts": {s.id: _share_context(db, user, s) for s in schedules},
            "q": q,
            "kind": kind,
            "status": status,
        },
    )


# ---------- Create ----------


def _target_options(db: Session, user: User, all_keepers: bool = False):
    """Selectable targets for the create/edit forms, plus the reptile rows.

    Only the target's owner (or an admin) may manage a schedule's
    definition, so keepers only see targets they own; admins see everything
    scoped to them. The reptile rows back the ``reptile_defaults`` prefill
    map (see ``_reptile_default_map``); the (id, name) lists drive the
    selects."""
    if user.role == "admin":
        reptile_scope = scoped_filter(Reptile, user, db, "reptile", all_keepers)
        query = select(Reptile).where(Reptile.status == "active").order_by(Reptile.name)
        if reptile_scope is not None:
            query = query.where(reptile_scope)
        reptile_rows = list(db.scalars(query).all())
        reptiles = [(r.id, r.name) for r in reptile_rows]
        enclosure_scope = scoped_filter(Enclosure, user, db, "enclosure", all_keepers)
        query = select(Enclosure).order_by(Enclosure.name)
        if enclosure_scope is not None:
            query = query.where(enclosure_scope)
        enclosures = [(e.id, e.name) for e in db.scalars(query).all()]
        return reptiles, enclosures, reptile_rows
    reptile_rows = list(
        db.scalars(
            select(Reptile)
            .where(Reptile.status == "active", Reptile.owner_id == user.id)
            .order_by(Reptile.name)
        ).all()
    )
    reptiles = [(r.id, r.name) for r in reptile_rows]
    enclosures = [
        (e.id, e.name)
        for e in db.scalars(
            select(Enclosure).where(Enclosure.owner_id == user.id).order_by(Enclosure.name)
        ).all()
    ]
    return reptiles, enclosures, reptile_rows


def _reptile_default_map(reptile_rows: list[Reptile]) -> dict[int, dict]:
    """``{reptile_id: {feeder_size_id, default_feeder_qty}}`` for the form's
    reptile-default prefill. The schedule form injects this as JSON and seeds
    the feeder size / quantity fields from it on create (the same defaults
    ``sync_default_feeder`` mirrors onto feeding schedules)."""
    return {
        r.id: {
            "feeder_size_id": r.default_feeder_size_id,
            "default_feeder_qty": r.default_feeder_qty,
        }
        for r in reptile_rows
    }


def _size_options(
    db: Session,
    user: User | None = None,
    all_keepers: bool = False,
    category: str | None = None,
    exclude_category: str | None = None,
) -> list[tuple[int, str]]:
    """Feeder-size choices, limited to feeders the user owns or has an
    ``edit`` share on (``user=None`` = unscoped, e.g. read-only contexts).
    Archived feeders and sizes are excluded — they're out of active rotation.
    ``category`` restricts the list to one consumable category and
    ``exclude_category`` drops one (e.g. ``"Bulb"`` for feeding lists); both
    match case-insensitively — legacy rows may be lowercase."""
    query = (
        select(FeederSize)
        .join(FeederItem, FeederSize.feeder_item_id == FeederItem.id)
        .where(FeederItem.is_archived.is_(False), FeederSize.is_archived.is_(False))
        .order_by(FeederSize.feeder_item_id, FeederSize.sort_order, FeederSize.name)
    )
    if category is not None:
        query = query.where(func.lower(FeederItem.category) == category.lower())
    if exclude_category is not None:
        query = query.where(func.lower(FeederItem.category) != exclude_category.lower())
    if user is not None:
        feeder_scope = scoped_edit_filter(FeederItem, user, db, "feeder", all_keepers)
        if feeder_scope is not None:
            query = query.where(FeederSize.feeder_item_id.in_(select(FeederItem.id).where(feeder_scope)))
    sizes = db.scalars(query).all()
    return [(s.id, _size_label(s)) for s in sizes]


# The quick-log feeding form offers statuses the full feeding form doesn't:
# "regurgitated" (widened the feedings CHECK constraint in 0011) and
# "skipped" — a pseudo-status that closes the cycle without logging a
# Feeding row, so it needs no constraint change of its own.
QUICK_LOG_STATUSES = ["accepted", "refused", "regurgitated", "skipped"]


def _quick_log_prefills(
    db: Session, schedules: list[Schedule], user: User | None = None, all_keepers: bool = False
) -> dict[int, dict]:
    """Prefill data for the quick-log feeding forms.

    Size defaults to the target reptile's last logged feeding, then the
    schedule's attached size, then the first size in the list. Quantity
    defaults to the schedule's ``default_feeder_qty``, then the reptile's
    own default, then the last logged quantity or 1. Status always starts
    at "accepted" with "deduct from stock" checked. The size list is
    limited to feeders the user owns or has an ``edit`` share on (bulbs
    excluded — these are feeding forms).
    """
    sizes = _size_options(db, user, all_keepers, exclude_category="Bulb")
    valid_ids = {sid for sid, _ in sizes}
    feeding_targets = {
        s.target_id for s in schedules if s.kind == "feeding" and s.target_type == "reptile"
    }
    last_by_reptile: dict[int, Feeding] = {}
    reptile_default_qty: dict[int, int | None] = {}
    if feeding_targets:
        for f in db.scalars(select(Feeding).where(Feeding.reptile_id.in_(feeding_targets))).all():
            current = last_by_reptile.get(f.reptile_id)
            if current is None or (f.fed_at, f.id) >= (current.fed_at, current.id):
                last_by_reptile[f.reptile_id] = f
        for r in db.scalars(select(Reptile).where(Reptile.id.in_(feeding_targets))).all():
            reptile_default_qty[r.id] = r.default_feeder_qty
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
        count = s.default_feeder_qty
        if not count and s.target_type == "reptile":
            count = reptile_default_qty.get(s.target_id)
        if not count:
            count = last.count if last is not None and last.count else 1
        prefills[s.id] = {
            "size_id": size_id,
            "count": count,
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
    reptiles, enclosures, reptile_rows = _target_options(db, user, all_keepers)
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
            # Feeder size / qty prefills keyed by reptile id — the form seeds
            # the feeding fields from these when a reptile is picked.
            "reptile_defaults": _reptile_default_map(reptile_rows),
            # Two category-scoped lists: feeding-style schedules pick from
            # prey/diet sizes, bulb replacement from "Bulb"-category sizes.
            # The form swaps between them as the kind changes.
            "sizes": _size_options(db, user, all_keepers, exclude_category="Bulb"),
            "bulb_sizes": _size_options(db, user, all_keepers, category="Bulb"),
            "today": local_today(),
            "error": None,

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
    reptiles, enclosures, reptile_rows = _target_options(db, user, all_keepers)
    sizes = _size_options(db, user, all_keepers, exclude_category="Bulb")
    bulb_sizes = _size_options(db, user, all_keepers, category="Bulb")
    # Has this schedule ever completed a cycle? A never-run schedule's date
    # field should default to its next due date ("first due" mode); a
    # schedule with run history defaults to "last done" mode anchored at
    # the stored anchor_date, so saving without touching the date doesn't
    # silently re-anchor the cycle.
    has_runs = db.scalar(
        select(ScheduleRun.id)
        .where(ScheduleRun.schedule_id == schedule.id)
        .limit(1)
    ) is not None
    # Keep the current selection visible even when it's outside the option
    # lists (e.g. an inactive reptile, or a feeder the user can't edit) so
    # saving doesn't silently drop it.
    if schedule.target_type == "reptile":
        if all(rid != schedule.target_id for rid, _ in reptiles):
            reptiles.append((schedule.target_id, target.name))
    elif all(eid != schedule.target_id for eid, _ in enclosures):
        enclosures.append((schedule.target_id, target.name))
    if schedule.feeder_size_id is not None:
        # Park the current size in the list its kind draws from, so the
        # select still shows it after the kind-based swap.
        size_pool = bulb_sizes if schedule.kind == "bulb_replacement" else sizes
        if all(sid != schedule.feeder_size_id for sid, _ in size_pool):
            fs = db.get(FeederSize, schedule.feeder_size_id)
            if fs is not None:
                size_pool.append((fs.id, f"{fs.item.name} — {fs.name}"))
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
            # Same prefill map as the create form — on edit the form only
            # fills fields the schedule leaves empty (see schedules_form.html).
            "reptile_defaults": _reptile_default_map(reptile_rows),
            "sizes": sizes,
            "bulb_sizes": bulb_sizes,
            "today": local_today(),
            "error": None,

            "schedule": schedule,
            "has_runs": has_runs,
            "due_date": utc_to_local_date(schedule.next_due_at),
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
    date_mode: str = Form("first_due"),
    name: str = Form(""),
    feeder_size_id: str = Form(""),
    default_feeder_qty: str = Form(""),
    days_of_week: list[str] = Form([]),
    is_active: str = Form("on"),
):
    if target_type not in ("reptile", "enclosure"):
        target_type = "reptile"
    if kind not in KIND_LABELS:
        kind = "feeding"
    mismatch = _kind_target_mismatch(kind, target_type)
    if mismatch:
        return flash_redirect("/schedules/new", mismatch)
    if unit not in UNITS:
        unit = "day"
    if date_mode not in ("first_due", "last_done"):
        date_mode = "first_due"
    try:
        period_int = int(period)
    except ValueError:
        return flash_redirect("/schedules/new", "Period must be a whole number.")
    if period_int <= 0:
        return flash_redirect("/schedules/new", "Period must be at least 1.")
    try:
        date.fromisoformat(anchor_date.strip())
    except ValueError:
        return flash_redirect("/schedules/new", "Pick a date.")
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
        if not _size_matches_kind(size, kind):
            return flash_redirect(
                "/schedules/new",
                "That size doesn't match the type of care — bulb replacement "
                "needs a bulb size, other kinds need a feeder/diet size.",
            )

    default_qty: int | None = None
    qty_raw = default_feeder_qty.strip()
    if qty_raw:
        if not qty_raw.isdigit():
            return flash_redirect("/schedules/new", "Default quantity must be a whole number.")
        default_qty = int(qty_raw)
        if default_qty <= 0:
            return flash_redirect("/schedules/new", "Default quantity must be at least 1.")

    name_str = name.strip() or _auto_schedule_name(period_int, unit, kind)
    days = parse_days_of_week(days_of_week)
    anchor_str, due_at = _resolve_form_due(
        anchor_date.strip(), date_mode, period_int, unit, days
    )
    schedule = Schedule(
        target_type=target_type,
        target_id=target_id_int,
        name=name_str,
        kind=kind,
        period=period_int,
        unit=unit,
        anchor_date=anchor_str,
        next_due_at=due_at,
        feeder_size_id=size.id if size else None,
        default_feeder_qty=default_qty,
        days_of_week=",".join(str(d) for d in sorted(days)) if days else None,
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
        "/schedules",
        f"Schedule created: {schedule.name} "
        f"(next due {utc_to_local_date(schedule.next_due_at)}).",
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
    date_mode: str = Form("first_due"),
    name: str = Form(""),
    feeder_size_id: str = Form(""),
    default_feeder_qty: str = Form(""),
    days_of_week: list[str] = Form([]),
    is_active: str = Form("on"),
):
    """Update a schedule's settings. Changing the anchor, period, unit, or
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
    mismatch = _kind_target_mismatch(kind, target_type)
    if mismatch:
        return flash_redirect(f"/schedules/{schedule_id}/edit", mismatch)
    if unit not in UNITS:
        unit = "day"
    if date_mode not in ("first_due", "last_done"):
        date_mode = "first_due"
    try:
        period_int = int(period)
    except ValueError:
        return flash_redirect(f"/schedules/{schedule_id}/edit", "Period must be a whole number.")
    if period_int <= 0:
        return flash_redirect(f"/schedules/{schedule_id}/edit", "Period must be at least 1.")
    try:
        date.fromisoformat(anchor_date.strip())
    except ValueError:
        return flash_redirect(f"/schedules/{schedule_id}/edit", "Pick a date.")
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
        if not _size_matches_kind(size, kind):
            return flash_redirect(
                f"/schedules/{schedule_id}/edit",
                "That size doesn't match the type of care — bulb replacement "
                "needs a bulb size, other kinds need a feeder/diet size.",
            )

    default_qty: int | None = None
    qty_raw = default_feeder_qty.strip()
    if qty_raw:
        if not qty_raw.isdigit():
            return flash_redirect(f"/schedules/{schedule_id}/edit", "Default quantity must be a whole number.")
        default_qty = int(qty_raw)
        if default_qty <= 0:
            return flash_redirect(f"/schedules/{schedule_id}/edit", "Default quantity must be at least 1.")

    days = parse_days_of_week(days_of_week)
    anchor_str, due_at = _resolve_form_due(
        anchor_date.strip(), date_mode, period_int, unit, days
    )
    # Capture the stored name before the edits land: if it's still an
    # auto-generated one (either the current pattern or the pre-fix "Every
    # 1 weeks"/"Every 12 months" ones), it gets regenerated below so editing
    # period/unit/kind doesn't leave a stale title behind. A custom name
    # never matches an auto pattern, so it's left alone.
    old_names = {
        _auto_schedule_name(schedule.period, schedule.unit, schedule.kind),
    }
    if schedule.unit == "month" and schedule.period == 12:
        old_names.add(f"Every {schedule.period} {schedule.unit}s — "
                      f"{KIND_LABELS[schedule.kind].lower()}")
    schedule.target_type = target_type
    schedule.target_id = target_id_int
    schedule.kind = kind
    schedule.period = period_int
    schedule.unit = unit
    schedule.anchor_date = anchor_str
    schedule.next_due_at = due_at
    schedule.feeder_size_id = size.id if size else None
    schedule.default_feeder_qty = default_qty
    schedule.days_of_week = ",".join(str(d) for d in sorted(days)) if days else None
    schedule.is_active = is_active.strip() in ("on", "1", "true", "yes")
    name_str = name.strip()
    if name_str:
        schedule.name = name_str
    elif schedule.name in old_names:
        schedule.name = _auto_schedule_name(period_int, unit, kind)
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
    deduct_stock: str = Form(""),
    back: str = Form(""),
):
    """One-click done for feeding/cleaning/supplement/custom schedules.

    ``deduct_stock`` only applies to bulb-replacement cycles (the checkbox
    on their done form): one bulb is deducted from the schedule's size when
    checked. Other kinds ignore it.

    ``back`` sends the user back to the page they acted on ("dashboard" →
    /, "enclosure" → the target enclosure — the enclosure detail page carries
    a bulb done form); the default destination is /schedules.
    """
    schedule, err = _load_schedule(db, user, schedule_id)
    if err is not None:
        return err
    dest = _back_dest(back, schedule)
    if schedule.kind == "weighing":
        # Weighing needs a weight value — use the inline grams form instead.
        return flash_redirect(dest, "Use the weight form on that schedule to log the weigh-in.")
    if schedule.kind == "feeding" and schedule.target_type == "reptile":
        # Feeding needs size/quantity/status — use the quick-log form instead.
        return flash_redirect(
            dest, "Use the feeding form on that schedule to log the feeding."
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
                        dest,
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
    elif schedule.kind == "bulb_replacement":
        # Close the cycle; no Event — the bulb itself is managed via
        # consumables and the shopping list. When the keeper checked
        # "Deduct stock", deduct one bulb from the schedule's size (same
        # untracked/archived skip rule as the enclosure-feeding branch).
        if deduct_stock.strip().lower() in ("on", "1", "true", "yes"):
            size = schedule.feeder_size
            if size is not None and size.item.track_inventory and not size.item.is_archived:
                stock = size.stock
                if stock is None:
                    stock = FeederStock(feeder_size_id=size.id)
                    db.add(stock)
                if stock.quantity < 1:
                    db.rollback()
                    return flash_redirect(
                        dest,
                        f"Out of stock for {size.item.name} — {size.name}; restock first.",
                    )
                stock.quantity -= 1
                stock.updated_at = now
                db.add(
                    StockMovement(
                        feeder_size_id=size.id,
                        delta=-1,
                        reason="replacement",
                        feeding_id=None,
                        user_id=user.id,
                    )
                )
                message = (
                    f"Bulb replacement recorded — 1 {size.item.name} — "
                    f"{size.name} deducted from stock."
                )
            else:
                message = "Bulb replacement cycle recorded (no tracked stock to deduct)."
        else:
            message = "Bulb replacement cycle recorded."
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

    return _finish_cycle(db, schedule, user, record, record_id, record_kind, message, dest=dest)


@router.post("/schedules/{schedule_id}/skip")
def schedule_skip(
    schedule_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    note: str = Form(""),
    back: str = Form("schedules"),
):
    """Skip the current cycle without logging a record: the due date closes
    and advances, any overdue alert resolves, and an optional note captures
    why. Works for every kind — unlike the done routes, skipping never needs
    a Feeding/Event row, so feeding and weighing schedules can be skipped
    too."""
    schedule, err = _load_schedule(db, user, schedule_id)
    if err is not None:
        return err
    return _skip_cycle(db, schedule, note, back)


@router.post("/schedules/{schedule_id}/done-weighing")
def schedule_done_weighing(
    schedule_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    grams: str = Form(""),
    notes: str = Form(""),
    back: str = Form(""),
):
    """Weighing schedules: capture the weight, then finish the cycle."""
    schedule, err = _load_schedule(db, user, schedule_id)
    if err is not None:
        return err
    dest = _back_dest(back, schedule)
    if schedule.kind != "weighing":
        return flash_redirect(dest, "That schedule doesn't take a weight.")
    if schedule.target_type != "reptile":
        # Enclosure weighing: nothing to weigh — record the run only.
        return _finish_cycle(db, schedule, user, None, None, None,
                             "Enclosure weighing cycle recorded.", dest=dest)
    try:
        grams_float = float(grams)
    except ValueError:
        return flash_redirect(dest, "Grams must be a number.")
    if grams_float <= 0:
        return flash_redirect(dest, "Grams must be greater than zero.")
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
        dest=dest,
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
    note: str = Form(""),
    back: str = Form(""),
):
    """Quick-log feeding form: log the Feeding row (deducting stock when
    checked), then finish the schedule cycle — all in one transaction.

    ``accepted == "skipped"`` is the form's pseudo-status: the cycle closes
    exactly like the /skip route (run row + advanced due date, no Feeding
    row), and the size/qty/deduct fields are ignored."""
    schedule, err = _load_schedule(db, user, schedule_id)
    if err is not None:
        return err
    dest = _back_dest(back, schedule)
    if schedule.kind != "feeding":
        return flash_redirect(dest, "That schedule isn't a feeding.")
    if schedule.target_type != "reptile":
        # Enclosure feedings have no single reptile to log a Feeding against;
        # the one-click done handles their stock deduction.
        return flash_redirect(dest, "Use the done button for that enclosure feeding.")
    reptile = db.get(Reptile, schedule.target_id)
    if reptile is None:
        return flash_redirect(dest, "The reptile for that schedule is gone.")

    if accepted == "skipped":
        # Nothing was fed — close the cycle without a record (same
        # bookkeeping as /skip; the optional note explains why).
        return _skip_cycle(db, schedule, note, back)

    if accepted not in QUICK_LOG_STATUSES:
        accepted = "accepted"
    try:
        count_int = int(count)
    except ValueError:
        return flash_redirect(dest, "Quantity must be a whole number.")
    if count_int <= 0:
        return flash_redirect(dest, "Quantity must be at least 1.")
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
            return flash_redirect(dest, "Feeder size not found.")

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
                dest,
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
    # A refusal is logged for the record but does NOT satisfy the cycle:
    # the schedule stays due so the keeper sees the animal awaits a retry.
    if accepted == "refused":
        db.commit()
        return flash_redirect(
            dest,
            f"Refusal logged for {reptile.name} — {schedule.name} stays due for a retry.",
        )
    # Completion re-anchors the cycle to the actual feeding date (today),
    # not the old due date — same rule as close_due_feeding_schedules.
    return _finish_cycle(
        db,
        schedule,
        user,
        feeding,
        feeding.id,
        "feeding",
        f"Feeding logged for {reptile.name} ({accepted}).",
        completed_day=local_today(),
        dest=dest,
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

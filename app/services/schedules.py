"""Shared schedule bookkeeping that routers call before committing.

``sync_default_feeder`` keeps a reptile's active feeding schedules aligned
with its profile default feeder/quantity, so the quick-log feeding form
(schedules.py ``_quick_log_prefills``) always offers the same prey the
reptile's profile says it eats. Callers own the commit — the helper only
stages attribute changes, matching the bulbs service pattern.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Reptile, Schedule


def sync_default_feeder(db: Session, reptile: Reptile) -> None:
    """Mirror a reptile's default feeder size/quantity onto its feeding schedules.

    The reptile's ``default_feeder_size_id`` / ``default_feeder_qty`` are the
    source of truth: every ACTIVE feeding schedule for the reptile is set to
    match them. A NULL default clears the schedule's value on purpose (the
    quick-log form then falls back to its other prefill rules). The default is
    mirrored even when it points at an archived feeder size — archive status
    is a display concern, not a reason to strip the schedule's link.

    Only active feeding schedules are touched (``kind == 'feeding'`` on a
    reptile target); paused schedules and other kinds (bulb_replacement,
    cleaning, …) keep whatever they carry. Does not commit — the caller
    commits (or rolls back) with its own transaction.
    """
    for schedule in db.scalars(
        select(Schedule).where(
            Schedule.target_type == "reptile",
            Schedule.target_id == reptile.id,
            Schedule.kind == "feeding",
            Schedule.is_active.is_(True),
        )
    ):
        schedule.feeder_size_id = reptile.default_feeder_size_id
        schedule.default_feeder_qty = reptile.default_feeder_qty
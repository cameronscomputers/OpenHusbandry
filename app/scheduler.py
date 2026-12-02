"""Background alert engine (M5).

An APScheduler background job (plus a manual "Run check now" endpoint)
evaluates:

- active schedules whose ``next_due_at`` has passed → one alert per schedule
  (``missed_feeding`` for feedings, ``missed_task`` otherwise), keyed
  ``overdue:schedule:<id>``;
- feeder sizes with stock at or below ``low_stock_at`` → one alert each,
  keyed ``low_stock:feeder_size:<id>`` — the same key M3's post-feeding
  alerts use, so both paths share a single row.

Upsert semantics mirror ``_low_stock_alert`` in ``feedings.py``: one row per
dedupe key; an already-open alert is left alone; a resolved alert is
re-opened (message/timestamp refreshed) when the condition recurs.

Home Assistant: if an ``ha_settings`` row (id=1) exists, newly raised alerts
are pushed via the configured notify service. The HA integration itself is
M6, so until it lands the push is a log-only stub (and the row is absent,
so it is skipped silently).
"""
from __future__ import annotations

import logging

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import select
from sqlalchemy.orm import Session

from .database import SessionLocal
from .models import (
    Alert,
    Enclosure,
    FeederStock,
    HASettings,
    Reptile,
    Schedule,
    utcnow,
)

logger = logging.getLogger("keeper.scheduler")

CHECK_INTERVAL_MINUTES = 5

_scheduler: BackgroundScheduler | None = None


def _target_names(db: Session, schedules: list[Schedule]) -> dict[tuple[str, int], str]:
    """Map (target_type, target_id) → display name for alert messages."""
    names: dict[tuple[str, int], str] = {}
    reptile_ids = {s.target_id for s in schedules if s.target_type == "reptile"}
    enclosure_ids = {s.target_id for s in schedules if s.target_type == "enclosure"}
    if reptile_ids:
        for r in db.scalars(select(Reptile).where(Reptile.id.in_(reptile_ids))):
            names[("reptile", r.id)] = r.name
    if enclosure_ids:
        for e in db.scalars(select(Enclosure).where(Enclosure.id.in_(enclosure_ids))):
            names[("enclosure", e.id)] = e.name
    return names


def _upsert_alert(
    db: Session,
    kind: str,
    reference_type: str,
    reference_id: int,
    message: str,
    dedupe_key: str,
) -> Alert | None:
    """One alert row per dedupe_key. An open alert is left alone; a resolved
    alert is re-opened (message/timestamp refreshed) when the condition
    recurs. Returns the alert only when a *new* row was created."""
    existing = db.scalar(select(Alert).where(Alert.dedupe_key == dedupe_key))
    if existing is not None:
        if existing.resolved_at is None:
            return None
        existing.resolved_at = None
        existing.message = message
        existing.created_at = utcnow()
        return None
    alert = Alert(
        kind=kind,
        reference_type=reference_type,
        reference_id=reference_id,
        message=message,
        dedupe_key=dedupe_key,
    )
    db.add(alert)
    return alert


def _overdue_schedules(db: Session) -> list[Schedule]:
    """Active schedules due on or before now (ISO-8601 text compares correctly)."""
    return list(
        db.scalars(
            select(Schedule).where(
                Schedule.is_active.is_(True), Schedule.next_due_at <= utcnow()
            )
        ).all()
    )


def _low_stock(db: Session) -> list[FeederStock]:
    return list(
        db.scalars(
            select(FeederStock).where(FeederStock.quantity <= FeederStock.low_stock_at)
        ).all()
    )


def _push_ha(ha: HASettings | None, alerts: list[Alert]) -> None:
    """Push newly raised alerts to Home Assistant (M6).

    Skipped silently until the HA integration exists (no ha_settings row).
    """
    if ha is None:
        return
    service = ha.notify_service or "reptile_keeper"
    for alert in alerts:
        # Stub until M6 wires the real HTTP push: Fernet-decoded token,
        # POST {base_url}/api/services/notify/{service}/call, payload tag =
        # alert.dedupe_key for HA-side dedup.
        logger.info(
            "HA notify (stub): service=%s tag=%s message=%r",
            service,
            alert.dedupe_key,
            alert.message,
        )


def run_check_now(db: Session) -> dict:
    """Evaluate due schedules and stock levels, upserting alerts.

    Commits its own work. Returns a small summary for the UI / job log.
    """
    newly_raised: list[Alert] = []

    # --- Overdue schedules -------------------------------------------------
    schedules = _overdue_schedules(db)
    names = _target_names(db, schedules)
    for s in schedules:
        target = names.get((s.target_type, s.target_id), "unknown target")
        if s.kind == "feeding":
            kind, label = "missed_feeding", "Feeding"
        else:
            kind, label = "missed_task", "Scheduled task"
        message = f"{label} overdue: {s.name} for {target} (due {s.next_due_at[:10]})"
        created = _upsert_alert(
            db, kind, "schedule", s.id, message, f"overdue:schedule:{s.id}"
        )
        if created is not None:
            newly_raised.append(created)

    # --- Low feeder stock ---------------------------------------------------
    for stock in _low_stock(db):
        size = stock.size
        message = (
            f"{size.item.name} — {size.name}: {stock.quantity} left "
            f"(threshold {stock.low_stock_at})"
        )
        created = _upsert_alert(
            db, "low_stock", "feeder_size", size.id, message, f"low_stock:feeder_size:{size.id}"
        )
        if created is not None:
            newly_raised.append(created)

    db.commit()

    _push_ha(db.get(HASettings, 1), newly_raised)
    return {
        "overdue_schedules": len(schedules),
        "low_stock_sizes": len(_low_stock(db)),
        "new_alerts": len(newly_raised),
    }


def _job() -> None:
    try:
        with SessionLocal() as db:
            summary = run_check_now(db)
        logger.info("Scheduled check: %s", summary)
    except Exception:
        logger.exception("Scheduled alert check failed")


def start() -> None:
    """Start the background checker. Idempotent."""
    global _scheduler
    if _scheduler is not None:
        return
    _scheduler = BackgroundScheduler(daemon=True)
    _scheduler.add_job(
        _job,
        "interval",
        minutes=CHECK_INTERVAL_MINUTES,
        id="alert-check",
        max_instances=1,
        coalesce=True,
    )
    _scheduler.start()
    # Run once right after boot so a fresh deploy surfaces existing issues.
    _scheduler.add_job(_job, "date", id="alert-check-initial")
    logger.info("Alert checker started (every %d minutes)", CHECK_INTERVAL_MINUTES)


def stop() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None

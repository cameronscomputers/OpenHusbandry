"""Background alert engine (M5) + Home Assistant poller (M6).

An APScheduler background job (plus a manual "Run check now" endpoint)
evaluates:

- active schedules whose due date has fully passed in the viewer's local
  timezone (today is strictly after the due date's local calendar date) →
  one alert per schedule (``missed_feeding`` for feedings, ``missed_task``
  otherwise), keyed ``overdue:schedule:<id>``;
- feeder sizes with stock strictly below ``low_stock_at`` (and a threshold
  above zero — 0 disables alerting) → one alert each, keyed
  ``low_stock:feeder_size:<id>`` — the same key M3's post-feeding alerts
  use, so both paths share a single row. Open alerts whose condition no
  longer holds (stock recovered, tracking off, item archived) are resolved
  automatically by the same check.

Upsert semantics mirror ``_low_stock_alert`` in ``feedings.py``: one row per
dedupe key; an already-open alert is left alone; a resolved alert is
re-opened (message/timestamp refreshed) when the condition recurs.

Home Assistant (M6): a second interval job polls HA every
``poll_interval_seconds`` (default 120) **only when an ``ha_settings`` row
(id=1) exists** — the page loads never touch HA. One bulk ``/api/states``
call feeds all active mappings; numeric readings are cached in ``ha_cache``
and checked against min/max thresholds (``sensor_out_of_range`` alerts,
resolved when the reading returns in range). An HTTP failure sets
``last_error`` and raises a single deduped ``ha_offline`` alert; the next
successful poll clears both. Newly raised alerts are pushed through the
configured ``notify.*`` service with ``data.tag`` = the alert's dedupe key,
so HA mobile notifications replace in place instead of stacking.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import delete as sa_delete
from sqlalchemy import func
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .database import SessionLocal
from .ha import HAError, InvalidToken, decrypt_token, ha_history_period, ha_notify_push, ha_states
from .timeutil import local_today, utc_to_local_date
from .models import (
    Alert,
    Enclosure,
    FeederItem,
    FeederSize,
    FeederStock,
    HAEntityMapping,
    HACache,
    HAHistory,
    HASettings,
    Reptile,
    ResourceShare,
    Schedule,
    User,
    UserNotificationPref,
    utcnow,
)
from .webpush import send_to_user

logger = logging.getLogger("keeper.scheduler")

CHECK_INTERVAL_MINUTES = 5
DEFAULT_POLL_INTERVAL_SECONDS = 120
MIN_POLL_INTERVAL_SECONDS = 30
NOTIFY_TITLE = "OpenHusbandry alert"

# M6 history cache: 14-day sparkline window (the enclosure detail chart
# offers 24h/3d/7d/All timeframes plus zoom, so the cache keeps two weeks);
# each history cycle fetches at most HISTORY_CHUNK_SIZE entities, starting
# from the oldest-stale ones, so new sensors populate progressively within
# an hour (PLAN.md).
HISTORY_WINDOW_DAYS = 14
HISTORY_CHUNK_SIZE = 20
# Refetch overlap: incremental fetches start a little before the entity's
# newest cached row so HA-side backfills/restarts are picked up; the upsert
# dedupes on (entity_id, started_at).
HISTORY_OVERLAP_MINUTES = 10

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
    reference_id: int | None,
    message: str,
    dedupe_key: str,
    refresh_message: bool = False,
) -> Alert | None:
    """One alert row per dedupe_key. An open alert is left alone; a resolved
    alert is re-opened (message/timestamp refreshed) when the condition
    recurs. Returns the alert when a row was created *or* a resolved row was
    re-opened, and None when an identical alert is already open.

    ``refresh_message`` also updates an already-open alert's message in
    place (no re-open, no HA re-notify) so callers whose change alters the
    condition — e.g. a lowered low-stock threshold — keep the displayed
    text accurate."""
    existing = db.scalar(select(Alert).where(Alert.dedupe_key == dedupe_key))
    if existing is not None:
        if existing.resolved_at is None:
            if refresh_message:
                existing.message = message
            return None
        existing.resolved_at = None
        existing.message = message
        existing.created_at = utcnow()
        return existing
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
    """Active schedules whose due date has fully passed in the viewer's
    timezone. ``next_due_at`` is a UTC timestamp; its local calendar date is
    the due date, and an alert fires only once local today is strictly after
    it — a task due today is not overdue until tomorrow."""
    today = local_today()
    overdue: list[Schedule] = []
    for s in db.scalars(select(Schedule).where(Schedule.is_active.is_(True))):
        due = utc_to_local_date(s.next_due_at)
        if due and due < today:
            overdue.append(s)
    return overdue


def _low_stock(db: Session) -> list[FeederStock]:
    """Low-stock rows for tracked feeders only — archived feeders and sizes
    are out of rotation, untracked consumables have no stock to track,
    buy-as-needed sizes (``restock`` off) never alert, and a threshold of 0
    disables alerting. The comparison is strict: stock exactly at the
    threshold is not low."""
    return list(
        db.scalars(
            select(FeederStock)
            .join(FeederSize, FeederStock.feeder_size_id == FeederSize.id)
            .join(FeederItem, FeederSize.feeder_item_id == FeederItem.id)
            .where(
                FeederStock.quantity < FeederStock.low_stock_at,
                FeederStock.low_stock_at > 0,
                FeederItem.is_archived.is_(False),
                FeederItem.track_inventory.is_(True),
                FeederSize.restock.is_(True),
                FeederSize.is_archived.is_(False),
            )
        ).all()
    )


def _alert_resource(
    db: Session, alert: Alert
) -> tuple[str, int] | None:
    """The (resource_type, resource_id) an alert is about, or None when it is
    global (low stock, HA offline — nothing per-resource to mute against).

    - schedule alerts belong to the schedule's target (reptile/enclosure);
    - sensor alerts belong to the mapped enclosure;
    - low stock is room-wide and has no single resource.
    """
    if alert.reference_type == "schedule":
        schedule = db.get(Schedule, alert.reference_id or 0)
        if schedule is None or schedule.target_type not in ("reptile", "enclosure"):
            return None
        return schedule.target_type, schedule.target_id
    if alert.reference_type == "ha_entity_mapping":
        mapping = db.get(HAEntityMapping, alert.reference_id or 0)
        if mapping is None:
            return None
        return "enclosure", mapping.enclosure_id
    return None


def _resource_recipients(db: Session, resource_type: str, resource_id: int) -> list[User]:
    """Users to notify about a resource: its owner, everyone it is shared
    with, and admins (who can see everything)."""
    model = Reptile if resource_type == "reptile" else Enclosure
    recipients: dict[int, User] = {}
    target = db.get(model, resource_id)
    if target is not None:
        if target.owner_id is not None:
            owner = db.get(User, target.owner_id)
            if owner is not None:
                recipients[owner.id] = owner
        for share in db.scalars(
            select(ResourceShare).where(
                ResourceShare.resource_type == resource_type,
                ResourceShare.resource_id == resource_id,
            )
        ):
            user = db.get(User, share.shared_with_user_id)
            if user is not None:
                recipients[user.id] = user
    for user in db.scalars(select(User).where(User.role == "admin")):
        recipients[user.id] = user
    return list(recipients.values())


def _muted(db: Session, user: User, resource: tuple[str, int] | None) -> bool:
    """True when this user explicitly muted this resource (an enabled=0 row).
    No row means enabled — only an explicit opt-out suppresses."""
    if resource is None:
        return False
    resource_type, resource_id = resource
    return (
        db.scalar(
            select(UserNotificationPref.id).where(
                UserNotificationPref.user_id == user.id,
                UserNotificationPref.resource_type == resource_type,
                UserNotificationPref.resource_id == resource_id,
                UserNotificationPref.enabled.is_(False),
            )
        )
        is not None
    )


def _push_ha(ha: HASettings | None, alerts: list[Alert]) -> None:
    """Fan newly raised alerts out to Home Assistant (M6 + per-keeper targets).

    Each alert goes to the users it is relevant to — the schedule target's
    owner/share-holders/admins for schedules, the mapped enclosure's
    viewers for sensor alerts, and every user for room-wide ones (low stock,
    HA offline). A per-resource mute (``user_notification_prefs`` with
    enabled=0) suppresses a recipient; everyone else is pushed to their own
    ``users.ha_notify_service``, falling back to the global
    ``ha_settings.notify_service``. The ``tag`` (the alert's dedupe key)
    makes HA mobile-app notifications replace in place when the same alert
    re-raises, and identical (service, tag) pairs are pushed only once so a
    group of keepers sharing one global service gets a single notification.

    Skipped silently until an ``ha_settings`` row exists. A notify failure
    never breaks the alert engine (the alert rows are already committed).
    """
    if ha is None or not alerts:
        return
    try:
        token = decrypt_token(ha.token_ciphertext)
    except InvalidToken:
        logger.error("HA token no longer decrypts (key changed?) — notify skipped")
        return
    # Callers have already committed; a fresh session keeps the recipient
    # lookups independent of their (possibly closed) sessions.
    with SessionLocal() as db:
        pushed: set[tuple[str, str]] = set()
        for alert in alerts:
            if alert.silenced:
                # Silenced alerts stay open in the UI but never push.
                continue
            resource = _alert_resource(db, alert)
            if resource is None:
                # Room-wide alert: every user is a recipient.
                recipients = list(db.scalars(select(User).order_by(User.id)).all())
            else:
                recipients = _resource_recipients(db, resource[0], resource[1])
            for user in recipients:
                if _muted(db, user, resource):
                    continue
                service = user.ha_notify_service or ha.notify_service
                if not service:
                    continue
                key = (service, alert.dedupe_key)
                if key in pushed:
                    continue
                pushed.add(key)
                try:
                    ha_notify_push(
                        ha.base_url,
                        token,
                        service,
                        NOTIFY_TITLE,
                        alert.message,
                        alert.dedupe_key,
                    )
                except Exception as exc:
                    logger.warning(
                        "HA notify push failed (user %d, %s): %s",
                        user.id,
                        alert.dedupe_key,
                        exc,
                    )


def _alert_url(db: Session, alert: Alert) -> str:
    """Deep link for a pushed notification: the resource the alert is about.

    - schedule alerts → the schedule's target (reptile/enclosure detail),
      falling back to /schedules when the target is gone or unsupported;
    - sensor alerts → the mapped enclosure's detail page;
    - low stock → the feeder inventory page;
    - anything else (HA offline, …) → the dashboard.
    """
    if alert.reference_type == "schedule":
        schedule = db.get(Schedule, alert.reference_id or 0)
        if schedule is not None:
            if schedule.target_type == "reptile":
                return f"/reptiles/{schedule.target_id}"
            if schedule.target_type == "enclosure":
                return f"/enclosures/{schedule.target_id}"
        return "/schedules"
    if alert.reference_type == "ha_entity_mapping":
        mapping = db.get(HAEntityMapping, alert.reference_id or 0)
        if mapping is not None:
            return f"/enclosures/{mapping.enclosure_id}"
        return "/"
    if alert.reference_type == "feeder_size":
        return "/consumables"
    return "/"


def _push_web(alerts: list[Alert]) -> None:
    """Fan newly raised alerts out to Web Push subscriptions (v1.2.0).

    Mirrors ``_push_ha``'s fan-out: the same recipients (owner/share-holders/
    admins, every user for room-wide alerts), the same per-resource mute, the
    same ``alert.silenced`` skip. Payloads carry ``title``/``body``/``url``/
    ``icon``; the service worker renders them as notifications. Push delivery
    is best-effort — ``send_to_user`` never raises and prunes dead
    subscriptions (HTTP 404/410) itself, and this wrapper logs any surprise
    instead of breaking the alert engine (the rows are already committed).
    """
    if not alerts:
        return
    try:
        # Callers have already committed; a fresh session keeps the recipient
        # lookups independent of their (possibly closed) sessions.
        with SessionLocal() as db:
            for alert in alerts:
                if alert.silenced:
                    continue
                resource = _alert_resource(db, alert)
                if resource is None:
                    recipients = list(db.scalars(select(User).order_by(User.id)).all())
                else:
                    recipients = _resource_recipients(db, resource[0], resource[1])
                url = _alert_url(db, alert)
                for user in recipients:
                    if _muted(db, user, resource):
                        continue
                    send_to_user(
                        db,
                        user,
                        {
                            "title": NOTIFY_TITLE,
                            "body": alert.message,
                            "url": url,
                            "icon": "/static/img/icon-192.png",
                        },
                    )
    except Exception as exc:
        logger.warning("Web push fan-out failed: %s", exc)


def run_check_now(db: Session) -> dict:
    """Evaluate due schedules and stock levels, upserting alerts; resolve
    open low-stock alerts whose condition no longer holds.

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
        message = (
            f"{label} overdue: {s.name} for {target} "
            f"(due {utc_to_local_date(s.next_due_at)})"
        )
        created = _upsert_alert(
            db, kind, "schedule", s.id, message, f"overdue:schedule:{s.id}"
        )
        if created is not None:
            newly_raised.append(created)

    # --- Low feeder stock ---------------------------------------------------
    low_stock_rows = _low_stock(db)
    for stock in low_stock_rows:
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

    # --- Stale low-stock alerts ---------------------------------------------
    # The feeder routers only re-sync alerts on their own writes, so stock
    # restored through another path — or tracking turned off / an item
    # archived — would otherwise leave the alert open forever. Resolve any
    # open low-stock alert whose condition no longer holds.
    current_keys = {f"low_stock:feeder_size:{s.id}" for s in low_stock_rows}
    stale_query = select(Alert).where(
        Alert.kind == "low_stock", Alert.resolved_at.is_(None)
    )
    if current_keys:
        stale_query = stale_query.where(Alert.dedupe_key.notin_(current_keys))
    for alert in db.scalars(stale_query):
        alert.resolved_at = utcnow()

    db.commit()

    _push_ha(db.get(HASettings, 1), newly_raised)
    _push_web(newly_raised)
    return {
        "overdue_schedules": len(schedules),
        "low_stock_sizes": len(low_stock_rows),
        "new_alerts": len(newly_raised),
    }


def _job() -> None:
    try:
        with SessionLocal() as db:
            summary = run_check_now(db)
        logger.info("Scheduled check: %s", summary)
    except Exception:
        logger.exception("Scheduled alert check failed")


# ---------- Home Assistant poller (M6) -------------------------------------


def _numeric(state: str) -> float | None:
    try:
        return float(state)
    except (TypeError, ValueError):
        return None


def _ha_poll_once(db: Session, ha: HASettings) -> dict:
    """One poll: bulk /api/states → cache active readings → threshold alerts.

    Commits its own work. Raises ``HAError`` (or a transport error) on
    failure; the caller records ``last_error`` + the offline alert.
    """
    try:
        token = decrypt_token(ha.token_ciphertext)
    except InvalidToken as exc:
        raise HAError("Stored HA token no longer decrypts (key changed?).") from exc
    states = ha_states(ha.base_url, token)

    by_id = {
        e["entity_id"]: e
        for e in states
        if isinstance(e, dict) and isinstance(e.get("entity_id"), str)
    }
    mappings = db.scalars(
        select(HAEntityMapping).where(HAEntityMapping.is_active.is_(True))
    ).all()
    enclosure_names = {
        e.id: e.name
        for e in db.scalars(
            select(Enclosure).where(
                Enclosure.id.in_({m.enclosure_id for m in mappings})
            )
        )
    }
    now = utcnow()
    newly_raised: list[Alert] = []
    updated = 0

    for m in mappings:
        entity = by_id.get(m.entity_id)
        state = entity.get("state") if entity else None
        if not isinstance(state, str):
            continue
        value = _numeric(state)
        if value is None:
            # unknown / unavailable / non-numeric: leave the cache row
            # untouched (stale values are expected to keep showing).
            continue

        cache = db.get(HACache, m.entity_id)
        if cache is None:
            cache = HACache(entity_id=m.entity_id)
            db.add(cache)
        cache.value = value
        cache.state = state
        attrs = entity.get("attributes") if isinstance(entity.get("attributes"), dict) else {}
        cache.unit = m.unit or attrs.get("unit_of_measurement")
        cache.updated_at = now
        updated += 1

        lo, hi = m.min_value, m.max_value
        out_of_range = (lo is not None and value < lo) or (hi is not None and value > hi)
        if out_of_range:
            if lo is not None and value < lo:
                bound = f"below safe min {lo:g}"
            else:
                bound = f"above safe max {hi:g}"
            name = enclosure_names.get(m.enclosure_id, "unknown enclosure")
            unit = cache.unit or ""
            message = (
                f"{m.entity_id} ({name}): {value:g}{unit} is {bound} "
                f"(safe range {lo if lo is not None else '—'}–{hi if hi is not None else '—'})"
            )
            created = _upsert_alert(
                db,
                "sensor_out_of_range",
                "ha_entity_mapping",
                m.id,
                message,
                f"sensor_out_of_range:{m.entity_id}",
            )
            if created is not None:
                newly_raised.append(created)
        else:
            # Back in range (or no thresholds): resolve the open alert, if any.
            open_alert = db.scalar(
                select(Alert).where(
                    Alert.dedupe_key == f"sensor_out_of_range:{m.entity_id}",
                    Alert.resolved_at.is_(None),
                )
            )
            if open_alert is not None:
                open_alert.resolved_at = now
                logger.info("Resolved %s", open_alert.dedupe_key)

    ha.last_sync_at = now
    ha.last_error = None
    # HA is reachable again: resolve the open ha_offline alert, if any.
    open_offline = db.scalar(
        select(Alert).where(
            Alert.dedupe_key == "ha_offline",
            Alert.resolved_at.is_(None),
        )
    )
    if open_offline is not None:
        open_offline.resolved_at = now
        logger.info("Resolved %s", open_offline.dedupe_key)
    db.commit()
    _push_ha(db.get(HASettings, 1), newly_raised)
    _push_web(newly_raised)
    return {"mappings": len(mappings), "readings": updated, "new_alerts": len(newly_raised)}


def _ha_poll_job() -> None:
    """Interval job: poll HA when (and only when) settings exist."""
    try:
        with SessionLocal() as db:
            ha = db.get(HASettings, 1)
            if ha is None or not ha.base_url:
                return
            try:
                summary = _ha_poll_once(db, ha)
                logger.info("HA poll: %s", summary)
            except Exception as exc:
                # HA down / bad token / transport error: record it, raise a
                # single deduped offline alert, and retry on the next tick.
                ha.last_error = str(exc)
                created = _upsert_alert(
                    db,
                    "ha_offline",
                    None,
                    None,
                    f"Home Assistant unreachable: {exc}",
                    "ha_offline",
                )
                db.commit()
                if created is not None:
                    _push_ha(db.get(HASettings, 1), [created])
                    _push_web([created])
                logger.warning("HA poll failed: %s", exc)
    except Exception:
        logger.exception("HA poll job failed")


def _ha_history_candidates(db: Session, poll_interval: int) -> list[HAEntityMapping]:
    """Active temperature/humidity mappings whose cached history is stale.

    Stale means no rows in ``ha_history`` yet (never fetched) or the
    entity's newest cached row is more than two poll intervals old (the
    sparkline's right edge has fallen behind). Ordered oldest-first so
    each chunk starts with the least-fresh sensors.
    """
    mappings = db.scalars(
        select(HAEntityMapping).where(
            HAEntityMapping.is_active.is_(True),
            HAEntityMapping.kind.in_(("temperature", "humidity")),
        )
    ).all()
    if not mappings:
        return []
    latest: dict[str, str | None] = {}
    for entity_id, row in db.execute(
        select(HAHistory.entity_id, func.max(HAHistory.started_at)).group_by(
            HAHistory.entity_id
        )
    ):
        latest[entity_id] = row
    stale_after = (
        datetime.now(timezone.utc) - timedelta(seconds=2 * poll_interval)
    ).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    candidates = [
        m
        for m in mappings
        if latest.get(m.entity_id) is None or latest[m.entity_id] < stale_after
    ]
    candidates.sort(key=lambda m: latest.get(m.entity_id) or "")
    return candidates


def _ha_history_once(db: Session, ha: HASettings) -> dict:
    """One history cycle: fetch a chunk of stale sensors into ha_history.

    Commits its own work. Raises ``HAError`` (or a transport error) on
    failure — the caller just logs it (the states poller owns the offline
    alert and ``last_error``).
    """
    poll_interval = ha.poll_interval_seconds or DEFAULT_POLL_INTERVAL_SECONDS
    candidates = _ha_history_candidates(db, int(poll_interval))[:HISTORY_CHUNK_SIZE]
    if not candidates:
        return {"candidates": 0, "entities": 0, "rows": 0, "pruned": 0}

    now = datetime.now(timezone.utc)
    window_start = now - timedelta(days=HISTORY_WINDOW_DAYS)
    now_str = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    # Entities with no cached history need the full 7-day window; stale
    # ones only need the tail since their newest row (minus overlap).
    fetch_starts: dict[str, datetime] = {}
    for m in candidates:
        newest = db.scalar(
            select(func.max(HAHistory.started_at)).where(
                HAHistory.entity_id == m.entity_id
            )
        )
        if newest is None:
            fetch_starts[m.entity_id] = window_start
        else:
            newest_dt = datetime.fromisoformat(newest.replace("Z", "+00:00"))
            fetch_starts[m.entity_id] = max(
                window_start, newest_dt - timedelta(minutes=HISTORY_OVERLAP_MINUTES)
            )

    try:
        token = decrypt_token(ha.token_ciphertext)
    except InvalidToken as exc:
        raise HAError("Stored HA token no longer decrypts (key changed?).") from exc

    fetched = 0
    rows = 0

    # HA only honors the first filter_entity_id param, so fetch one entity
    # per request (≤ HISTORY_CHUNK_SIZE requests per cycle).
    for m in candidates:
        entries = ha_history_period(
            ha.base_url,
            token,
            fetch_starts[m.entity_id].strftime("%Y-%m-%dT%H:%M:%SZ"),
            m.entity_id,
            now_str,
        )
        fetched += 1
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            state = entry.get("state")
            try:
                value = float(state)
            except (TypeError, ValueError):
                continue  # unknown / unavailable — no history point
            # Newer HA omits the legacy started_at key; last_updated is
            # when this state was written, which is the reading time.
            raw_ts = (
                entry.get("started_at")
                or entry.get("last_updated")
                or entry.get("last_changed")
            )
            if not isinstance(raw_ts, str):
                continue
            # Normalize HA's ISO timestamps to the app's canonical UTC
            # format (millisecond + Z) so string comparisons in the
            # staleness check and prune below are exact.
            try:
                dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                started_at = (
                    dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
                )
            except ValueError:
                continue  # unparseable timestamp — skip the point
            db.execute(
                sqlite_insert(HAHistory)
                .values(entity_id=m.entity_id, started_at=started_at, value=value)
                .on_conflict_do_nothing(index_elements=["entity_id", "started_at"])
            )
            rows += 1

    # Drop rows that fell out of the 14-day window.
    cutoff = window_start.strftime("%Y-%m-%dT%H:%M:%SZ")
    pruned = db.execute(
        sa_delete(HAHistory).where(HAHistory.started_at < cutoff)
    ).rowcount or 0
    db.commit()
    return {
        "candidates": len(candidates),
        "entities": fetched,
        "rows": rows,
        "pruned": pruned,
    }


def _ha_history_job() -> None:
    """Interval job: fill the 14-day history cache (never page-facing)."""
    try:
        with SessionLocal() as db:
            ha = db.get(HASettings, 1)
            if ha is None or not ha.base_url:
                return
            try:
                summary = _ha_history_once(db, ha)
                logger.info("HA history: %s", summary)
            except Exception as exc:
                # Degrades to a stale sparkline until the next cycle; the
                # states poller owns last_error and the ha_offline alert.
                logger.warning("HA history fetch failed: %s", exc)
    except Exception:
        logger.exception("HA history job failed")


def _ha_poll_interval_seconds() -> int:
    """Poll interval from the settings row, defaulting to 120s."""
    interval = DEFAULT_POLL_INTERVAL_SECONDS
    try:
        with SessionLocal() as db:
            ha = db.get(HASettings, 1)
            if ha is not None and ha.poll_interval_seconds:
                interval = int(ha.poll_interval_seconds)
    except Exception:
        logger.exception("Could not read HA poll interval; using default")
    return max(MIN_POLL_INTERVAL_SECONDS, interval)


def start() -> None:
    """Start the background checker + HA poller. Idempotent."""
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
    poll_seconds = _ha_poll_interval_seconds()
    _scheduler.add_job(
        _ha_poll_job,
        "interval",
        seconds=poll_seconds,
        id="ha-poll",
        max_instances=1,
        coalesce=True,
    )
    _scheduler.add_job(_ha_poll_job, "date", id="ha-poll-initial")
    # History fills the 7-day cache on the same cadence as the states
    # poller; the two jobs are independent so one failing never blocks
    # the other (history failures degrade to a stale sparkline).
    _scheduler.add_job(
        _ha_history_job,
        "interval",
        seconds=poll_seconds,
        id="ha-history",
        max_instances=1,
        coalesce=True,
    )
    _scheduler.add_job(_ha_history_job, "date", id="ha-history-initial")
    logger.info(
        "Alert checker started (every %d minutes); HA poller + history every %ds",
        CHECK_INTERVAL_MINUTES,
        poll_seconds,
    )


def stop() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None

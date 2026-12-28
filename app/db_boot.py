"""Boot-time database preparation for the container entrypoint.

`alembic upgrade head` alone crash-loops on databases that were created by
`Base.metadata.create_all` (the safety net in app.main, and the path older
installs used) instead of by the migration chain: every table already
exists but ``alembic_version`` is empty, so alembic tries to re-create
tables that are already there and fails.

Before upgrading, detect that state and stamp the database at head so the
upgrade becomes a no-op. A database with a schema but no stamp is, by
construction, a create_all database — it reflects the current models, so
head is the correct stamp. Empty or brand-new databases are left to the
normal migration chain.
"""
from __future__ import annotations

import sys

from sqlalchemy import inspect, text

from app.database import engine

# Tables created by the very first migration (0001_initial). If none of
# them exist, the database is empty and alembic should build it from
# scratch — no stamping.
_CORE_TABLES = {"users", "reptiles", "enclosures", "feedings", "events"}


def _has_schema_but_no_stamp() -> bool:
    """True when the DB has app tables but an empty/missing alembic stamp."""
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if not tables & _CORE_TABLES:
        return False  # empty database — let the migrations build it
    if "alembic_version" not in tables:
        return True
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT version_num FROM alembic_version")).all()
    return not rows


def _repair_auto_schedule_names() -> None:
    """One-time data repair: schedules created before the auto-name fixes
    carry pre-fix auto-generated names — "Every 1 weeks — feeding" (the
    generator pluralised even period 1) or "Every 12 months — feeding" (now
    reads "Every year — feeding"). Rename any row whose name still matches
    the old pattern to the corrected form; custom names never match the
    pattern and are left alone. Overdue-alert messages embed the schedule
    name, so open alerts get the same substitution."""
    from sqlalchemy import select

    from app.database import SessionLocal
    from app.models import Alert, Schedule
    from app.routers.schedules import KIND_LABELS, _auto_schedule_name

    def old_auto_name(period: int, unit: str, kind: str) -> str:
        # The pre-fix generator's exact format (plural even for period 1).
        label = KIND_LABELS.get(kind, kind).lower()
        units = unit if unit == "day" else unit + "s"
        return f"Every {period} {units} — {label}"

    with SessionLocal() as db:
        renamed = 0
        for s in db.scalars(select(Schedule)).all():
            old = old_auto_name(s.period, s.unit, s.kind)
            if s.name != old:
                continue
            s.name = _auto_schedule_name(s.period, s.unit, s.kind)
            renamed += 1
            open_alerts = db.scalars(
                select(Alert).where(
                    Alert.reference_type == "schedule",
                    Alert.reference_id == s.id,
                    Alert.resolved_at.is_(None),
                )
            ).all()
            for a in open_alerts:
                a.message = a.message.replace(old, s.name)
        if renamed:
            db.commit()
            print(
                f"db_boot: renamed {renamed} auto-generated schedule name(s) "
                "(singular/yearly fix)",
                flush=True,
            )


def prepare() -> None:
    """Stamp-then-upgrade; safe to run on every boot."""
    from alembic import command
    from alembic.config import Config

    cfg = Config("alembic.ini")
    if _has_schema_but_no_stamp():
        print(
            "db_boot: database has a schema but no alembic stamp "
            "(legacy create_all install) — stamping head before upgrade",
            flush=True,
        )
        command.stamp(cfg, "head")
    command.upgrade(cfg, "head")
    _repair_auto_schedule_names()


if __name__ == "__main__":
    try:
        prepare()
    except Exception as exc:  # pragma: no cover — entrypoint guard
        print(f"db_boot: database preparation failed: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1)
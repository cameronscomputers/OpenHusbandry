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


if __name__ == "__main__":
    try:
        prepare()
    except Exception as exc:  # pragma: no cover — entrypoint guard
        print(f"db_boot: database preparation failed: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1)
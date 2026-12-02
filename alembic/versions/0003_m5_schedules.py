"""M5 schedules: replace schedule kinds with care-schedule kinds

Replaces the schedules.kind check set ('feeding','substrate','health_check',
'other') with ('feeding','cleaning','supplement','weighing','custom').
SQLite cannot ALTER a CHECK in place, so the schedules table is rebuilt and
its data copied (same staging pattern as 0002_m4_care). schedule_runs is
rebuilt in the same pass so its CASCADE FK points at the new table; its
unique (schedule_id, due_date) constraint is preserved.

Revision ID: 0003_m5_schedules
Revises: 0002_m4_care
Create Date: 2026-12-01

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0003_m5_schedules"
down_revision: Union[str, None] = "0002_m4_care"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

M5_KINDS_CHECK = "kind IN ('feeding','cleaning','supplement','weighing','custom')"
ORIG_KINDS_CHECK = "kind IN ('feeding','substrate','health_check','other')"


def _rebuild_schedules(kind_check: str) -> None:
    """Recreate schedules (and its child schedule_runs) with a new kind CHECK.

    Child rows are copied into staging tables (FKs pointing at the staged
    parent) BEFORE the originals are dropped, in child-first order, so no
    dangling references ever exist — even with PRAGMA foreign_keys=ON.
    Renames rewrite FK references (SQLite >= 3.25).
    """
    op.execute(
        f"""
        CREATE TABLE schedules_m5 (
            id INTEGER NOT NULL,
            target_type TEXT NOT NULL,
            target_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            kind TEXT NOT NULL,
            period INTEGER NOT NULL,
            unit TEXT NOT NULL,
            anchor_date TEXT NOT NULL,
            next_due_at TEXT NOT NULL,
            feeder_size_id INTEGER,
            is_active BOOLEAN NOT NULL DEFAULT 1,
            created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')) NOT NULL,
            PRIMARY KEY (id),
            CHECK (target_type IN ('reptile','enclosure')),
            CHECK ({kind_check}),
            CHECK (unit IN ('day','week','month')),
            FOREIGN KEY (feeder_size_id) REFERENCES feeder_sizes (id) ON DELETE SET NULL
        )
        """
    )
    op.execute(
        """
        CREATE TABLE schedule_runs_m5 (
            id INTEGER NOT NULL,
            schedule_id INTEGER NOT NULL,
            due_date TEXT NOT NULL,
            feeding_id INTEGER,
            event_id INTEGER,
            created_at TEXT NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (schedule_id, due_date),
            FOREIGN KEY (schedule_id) REFERENCES schedules_m5 (id) ON DELETE CASCADE,
            FOREIGN KEY (feeding_id) REFERENCES feedings (id) ON DELETE SET NULL,
            FOREIGN KEY (event_id) REFERENCES events (id) ON DELETE SET NULL
        )
        """
    )

    # Copy data into the staged tables, then drop originals child-first.
    op.execute(
        "INSERT INTO schedules_m5 (id, target_type, target_id, name, kind, period,"
        " unit, anchor_date, next_due_at, feeder_size_id, is_active, created_at)"
        " SELECT id, target_type, target_id, name, kind, period, unit, anchor_date,"
        " next_due_at, feeder_size_id, is_active, created_at FROM schedules"
    )
    op.execute(
        "INSERT INTO schedule_runs_m5 (id, schedule_id, due_date, feeding_id,"
        " event_id, created_at) SELECT id, schedule_id, due_date, feeding_id,"
        " event_id, created_at FROM schedule_runs"
    )

    op.execute("DROP TABLE schedule_runs")
    op.execute("DROP TABLE schedules")

    op.execute("ALTER TABLE schedules_m5 RENAME TO schedules")
    op.execute("ALTER TABLE schedule_runs_m5 RENAME TO schedule_runs")

    # Indexes do not survive a table rebuild.
    op.execute(
        "CREATE INDEX idx_schedules_due ON schedules (next_due_at) WHERE is_active = 1"
    )


def upgrade() -> None:
    _rebuild_schedules(M5_KINDS_CHECK)


def downgrade() -> None:
    _rebuild_schedules(ORIG_KINDS_CHECK)

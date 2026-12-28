"""Bulb replacement: add 'bulb_replacement' to the schedules kind check set

Adds 'bulb_replacement' — a scheduled enclosure task whose ``feeder_size_id``
selects the bulb size to replace (bulbs are consumable feeder items with
sizes). SQLite cannot ALTER a CHECK in place, so the schedules table is
rebuilt and its data copied (same staging pattern as 0003/0004); schedule_runs
is rebuilt in the same pass so its CASCADE FK points at the new table, with
the 0025 ``skipped``/``note`` columns and the unique (schedule_id, due_date)
constraint preserved.

Revision ID: 0027_bulb_replacement
Revises: 0026_shopping_item_location
Create Date: 2026-12-19

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0027_bulb_replacement"
down_revision: Union[str, None] = "0026_shopping_item_location"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

BULB_KINDS_CHECK = (
    "kind IN ('feeding','cleaning','supplement','weighing',"
    "'custom','water_change','bulb_replacement')"
)
PREV_KINDS_CHECK = "kind IN ('feeding','cleaning','supplement','weighing','custom','water_change')"


def _rebuild_schedules(kind_check: str) -> None:
    """Recreate schedules (and its child schedule_runs) with a new kind CHECK.

    Child rows are copied into staging tables (FKs pointing at the staged
    parent) BEFORE the originals are dropped, in child-first order, so no
    dangling references ever exist — even with PRAGMA foreign_keys=ON.
    Renames rewrite FK references (SQLite >= 3.25). Stages every column that
    exists after 0025/0026 (``default_feeder_qty``, ``skipped``, ``note``).
    """
    # Drop any leftover staging tables so a re-run after a partial failure
    # can rebuild cleanly.
    op.execute("DROP TABLE IF EXISTS schedule_runs_bulb")
    op.execute("DROP TABLE IF EXISTS schedules_bulb")

    op.execute(
        f"""
        CREATE TABLE schedules_bulb (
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
            default_feeder_qty INTEGER,
            days_of_week TEXT,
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
        CREATE TABLE schedule_runs_bulb (
            id INTEGER NOT NULL,
            schedule_id INTEGER NOT NULL,
            due_date TEXT NOT NULL,
            feeding_id INTEGER,
            event_id INTEGER,
            skipped BOOLEAN NOT NULL DEFAULT 0,
            note TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (schedule_id, due_date),
            FOREIGN KEY (schedule_id) REFERENCES schedules_bulb (id) ON DELETE CASCADE,
            FOREIGN KEY (feeding_id) REFERENCES feedings (id) ON DELETE SET NULL,
            FOREIGN KEY (event_id) REFERENCES events (id) ON DELETE SET NULL
        )
        """
    )

    # Copy data into the staged tables, then drop originals child-first.
    op.execute(
        "INSERT INTO schedules_bulb (id, target_type, target_id, name, kind, period,"
        " unit, anchor_date, next_due_at, feeder_size_id, default_feeder_qty,"
        " days_of_week, is_active, created_at)"
        " SELECT id, target_type, target_id, name, kind, period, unit, anchor_date,"
        " next_due_at, feeder_size_id, default_feeder_qty, days_of_week, is_active,"
        " created_at FROM schedules"
    )
    op.execute(
        "INSERT INTO schedule_runs_bulb (id, schedule_id, due_date, feeding_id,"
        " event_id, skipped, note, created_at) SELECT id, schedule_id, due_date,"
        " feeding_id, event_id, skipped, note, created_at FROM schedule_runs"
    )

    op.execute("DROP TABLE schedule_runs")
    op.execute("DROP TABLE schedules")

    op.execute("ALTER TABLE schedules_bulb RENAME TO schedules")
    op.execute("ALTER TABLE schedule_runs_bulb RENAME TO schedule_runs")

    # Indexes do not survive a table rebuild.
    op.execute(
        "CREATE INDEX idx_schedules_due ON schedules (next_due_at) WHERE is_active = 1"
    )


def upgrade() -> None:
    _rebuild_schedules(BULB_KINDS_CHECK)


def downgrade() -> None:
    _rebuild_schedules(PREV_KINDS_CHECK)
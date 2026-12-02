"""Water change: add 'water_change' to events and schedules check sets

Adds 'water_change' to the events.event_type check set and to the
schedules.kind check set. SQLite cannot ALTER a CHECK in place, so both
tables are rebuilt and their data copied (same staging pattern as
0002_m4_care and 0003_m5_schedules). Their child tables (sheds,
schedule_runs) are rebuilt in the same pass so their FKs point at the
staged parents and are rewritten by the renames.

Revision ID: 0004_water_change
Revises: 0003_m5_schedules
Create Date: 2026-12-02

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0004_water_change"
down_revision: Union[str, None] = "0003_m5_schedules"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

WATER_EVENT_TYPES_CHECK = (
    "event_type IN ('shed_pre','shed_complete','shed_incomplete',"
    "'substrate_change','fecal','vet','health_note','medication',"
    "'cleaning','handling','water_change')"
)
PREV_EVENT_TYPES_CHECK = (
    "event_type IN ('shed_pre','shed_complete','shed_incomplete',"
    "'substrate_change','fecal','vet','health_note','medication',"
    "'cleaning','handling')"
)

WATER_KINDS_CHECK = (
    "kind IN ('feeding','cleaning','supplement','weighing','custom','water_change')"
)
PREV_KINDS_CHECK = "kind IN ('feeding','cleaning','supplement','weighing','custom')"


def _rebuild_tables(event_check: str, kind_check: str) -> None:
    """Recreate events and schedules with new CHECKs, carrying their children.

    Child rows are copied into staging tables (FKs pointing at the staged
    parents) BEFORE the originals are dropped, in child-first order, so no
    dangling references ever exist — even with PRAGMA foreign_keys=ON.
    Renames rewrite FK references (SQLite >= 3.25).
    """
    op.execute(
        f"""
        CREATE TABLE events_wc (
            id INTEGER NOT NULL,
            reptile_id INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            occurred_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')) NOT NULL,
            notes TEXT,
            user_id INTEGER,
            PRIMARY KEY (id),
            CHECK ({event_check}),
            FOREIGN KEY (reptile_id) REFERENCES reptiles (id) ON DELETE CASCADE,
            FOREIGN KEY (user_id) REFERENCES users (id)
        )
        """
    )
    op.execute(
        f"""
        CREATE TABLE schedules_wc (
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
        CREATE TABLE sheds_wc (
            id INTEGER NOT NULL,
            event_id INTEGER NOT NULL,
            quality TEXT NOT NULL DEFAULT 'complete',
            duration_days INTEGER,
            difficulty TEXT,
            assisted BOOLEAN NOT NULL DEFAULT 0,
            PRIMARY KEY (id),
            UNIQUE (event_id),
            CHECK (quality IN ('complete','incomplete')),
            CHECK (difficulty IN ('easy','moderate','hard')),
            FOREIGN KEY (event_id) REFERENCES events_wc (id) ON DELETE CASCADE
        )
        """
    )
    op.execute(
        """
        CREATE TABLE schedule_runs_wc (
            id INTEGER NOT NULL,
            schedule_id INTEGER NOT NULL,
            due_date TEXT NOT NULL,
            feeding_id INTEGER,
            event_id INTEGER,
            created_at TEXT NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (schedule_id, due_date),
            FOREIGN KEY (schedule_id) REFERENCES schedules_wc (id) ON DELETE CASCADE,
            FOREIGN KEY (feeding_id) REFERENCES feedings (id) ON DELETE SET NULL,
            FOREIGN KEY (event_id) REFERENCES events_wc (id) ON DELETE SET NULL
        )
        """
    )

    # Copy data into the staged tables, then drop originals child-first.
    op.execute(
        "INSERT INTO schedule_runs_wc (id, schedule_id, due_date, feeding_id,"
        " event_id, created_at) SELECT id, schedule_id, due_date, feeding_id,"
        " event_id, created_at FROM schedule_runs"
    )
    op.execute(
        "INSERT INTO sheds_wc (id, event_id, quality, duration_days, difficulty, assisted)"
        " SELECT id, event_id, quality, duration_days, difficulty, assisted FROM sheds"
    )
    op.execute(
        "INSERT INTO events_wc (id, reptile_id, event_type, occurred_at, notes, user_id)"
        " SELECT id, reptile_id, event_type, occurred_at, notes, user_id FROM events"
    )
    op.execute(
        "INSERT INTO schedules_wc (id, target_type, target_id, name, kind, period,"
        " unit, anchor_date, next_due_at, feeder_size_id, is_active, created_at)"
        " SELECT id, target_type, target_id, name, kind, period, unit, anchor_date,"
        " next_due_at, feeder_size_id, is_active, created_at FROM schedules"
    )

    op.execute("DROP TABLE schedule_runs")
    op.execute("DROP TABLE sheds")
    op.execute("DROP TABLE events")
    op.execute("DROP TABLE schedules")

    # Renames rewrite FK references (SQLite >= 3.25), so the staged FKs to
    # events_wc / schedules_wc become references to the renamed tables.
    op.execute("ALTER TABLE events_wc RENAME TO events")
    op.execute("ALTER TABLE schedules_wc RENAME TO schedules")
    op.execute("ALTER TABLE sheds_wc RENAME TO sheds")
    op.execute("ALTER TABLE schedule_runs_wc RENAME TO schedule_runs")

    # Indexes do not survive a table rebuild.
    op.execute(
        "CREATE INDEX idx_events_reptile_time ON events (reptile_id, occurred_at DESC)"
    )
    op.execute(
        "CREATE INDEX idx_schedules_due ON schedules (next_due_at) WHERE is_active = 1"
    )


def upgrade() -> None:
    _rebuild_tables(WATER_EVENT_TYPES_CHECK, WATER_KINDS_CHECK)


def downgrade() -> None:
    _rebuild_tables(PREV_EVENT_TYPES_CHECK, PREV_KINDS_CHECK)

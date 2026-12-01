"""M4 care logging: extend events.event_type, add sheds.assisted

Adds medication/cleaning/handling to the events.event_type check set
(SQLite cannot ALTER a CHECK in place — the events table is rebuilt and
its data copied), and adds a sheds.assisted boolean (assisted shed).

Child tables that reference events (sheds, schedule_runs) are rebuilt in
the same pass so their FKs point at the new table and their existing
constraints are preserved.

Revision ID: 0002_m4_care
Revises: 0001_initial
Create Date: 2026-12-01

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0002_m4_care"
down_revision: Union[str, None] = "0001_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UTC_NOW = sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ','now'))")

# M4 event types (models.Event and schema.sql kept in sync).
M4_EVENT_TYPES_CHECK = (
    "event_type IN ('shed_pre','shed_complete','shed_incomplete',"
    "'substrate_change','fecal','vet','health_note','medication',"
    "'cleaning','handling')"
)
ORIG_EVENT_TYPES_CHECK = (
    "event_type IN ('shed_pre','shed_complete','shed_incomplete',"
    "'substrate_change','fecal','vet','health_note')"
)


def _rebuild_care_tables(event_check: str, sheds_assisted: bool) -> None:
    """Recreate events with a new CHECK, carrying sheds/schedule_runs along.

    SQLite cannot modify a CHECK constraint in place, so the table is
    rebuilt. Child rows are copied into staging tables (FKs pointing at
    the staged parent) BEFORE the originals are dropped, in child-first
    order, so no dangling references ever exist — even with
    ``PRAGMA foreign_keys=ON``.
    """
    assisted_col = (
        ",\n            assisted BOOLEAN NOT NULL DEFAULT 0," if sheds_assisted else ""
    )
    op.execute(
        f"""
        CREATE TABLE events_m4 (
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
        CREATE TABLE sheds_m4 (
            id INTEGER NOT NULL,
            event_id INTEGER NOT NULL,
            quality TEXT NOT NULL DEFAULT 'complete',
            duration_days INTEGER,
            difficulty TEXT{assisted_col}
            PRIMARY KEY (id),
            UNIQUE (event_id),
            CHECK (quality IN ('complete','incomplete')),
            CHECK (difficulty IN ('easy','moderate','hard')),
            FOREIGN KEY (event_id) REFERENCES events_m4 (id) ON DELETE CASCADE
        )
        """
    )
    op.execute(
        """
        CREATE TABLE schedule_runs_m4 (
            id INTEGER NOT NULL,
            schedule_id INTEGER NOT NULL,
            due_date TEXT NOT NULL,
            feeding_id INTEGER,
            event_id INTEGER,
            created_at TEXT NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (schedule_id, due_date),
            FOREIGN KEY (schedule_id) REFERENCES schedules (id) ON DELETE CASCADE,
            FOREIGN KEY (feeding_id) REFERENCES feedings (id) ON DELETE SET NULL,
            FOREIGN KEY (event_id) REFERENCES events_m4 (id) ON DELETE SET NULL
        )
        """
    )

    # Copy data into the staged tables, then drop originals child-first.
    op.execute(
        "INSERT INTO events_m4 (id, reptile_id, event_type, occurred_at, notes, user_id)"
        " SELECT id, reptile_id, event_type, occurred_at, notes, user_id FROM events"
    )
    if sheds_assisted:
        op.execute(
            "INSERT INTO sheds_m4 (id, event_id, quality, duration_days, difficulty, assisted)"
            " SELECT id, event_id, quality, duration_days, difficulty, 0 FROM sheds"
        )
    else:
        op.execute(
            "INSERT INTO sheds_m4 (id, event_id, quality, duration_days, difficulty)"
            " SELECT id, event_id, quality, duration_days, difficulty FROM sheds"
        )
    op.execute(
        "INSERT INTO schedule_runs_m4 (id, schedule_id, due_date, feeding_id, event_id, created_at)"
        " SELECT id, schedule_id, due_date, feeding_id, event_id, created_at FROM schedule_runs"
    )

    op.execute("DROP TABLE sheds")
    op.execute("DROP TABLE schedule_runs")
    op.execute("DROP TABLE events")

    # Renames rewrite FK references (SQLite >= 3.25), so the staged FKs to
    # events_m4 become references to the renamed events table.
    op.execute("ALTER TABLE events_m4 RENAME TO events")
    op.execute("ALTER TABLE sheds_m4 RENAME TO sheds")
    op.execute("ALTER TABLE schedule_runs_m4 RENAME TO schedule_runs")

    # Indexes do not survive a table rebuild.
    op.execute(
        "CREATE INDEX idx_events_reptile_time ON events (reptile_id, occurred_at DESC)"
    )


def upgrade() -> None:
    _rebuild_care_tables(M4_EVENT_TYPES_CHECK, sheds_assisted=True)


def downgrade() -> None:
    _rebuild_care_tables(ORIG_EVENT_TYPES_CHECK, sheds_assisted=False)

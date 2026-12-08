"""Per-keeper HA notify target, notification prefs, feeding status widening

Adds users.ha_notify_service: the keeper's own Home Assistant notify service
(e.g. "notify.mobile_app_..."), used by the scheduler's per-keeper alert
fan-out. Creates user_notification_prefs so each user can opt in/out of
alerts per enclosure or reptile; the app treats a missing row as enabled.
Rebuilds the feedings table to widen the accepted CHECK constraint to also
allow 'regurgitated' (the quick-log feeding status).

Revision ID: 0011_ha_notify_and_prefs
Revises: 0010_shopping_order_qty
Create Date: 2026-12-05

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0011_ha_notify_and_prefs"
down_revision: Union[str, None] = "0010_shopping_order_qty"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    """True if ``column`` already exists on ``table`` in the live schema."""
    rows = op.get_bind().execute(sa.text(f"PRAGMA table_info({table})")).fetchall()
    return any(row[1] == column for row in rows)


def _has_table(table: str) -> bool:
    """True if ``table`` already exists in the live schema."""
    insp = sa.inspect(op.get_bind())
    return table in insp.get_table_names() + insp.get_view_names()


def _has_index(table: str, index: str) -> bool:
    """True if ``index`` already exists on ``table``."""
    insp = sa.inspect(op.get_bind())
    return index in {i["name"] for i in insp.get_indexes(table)}


def _table_sql(table: str) -> str:
    """The CREATE TABLE statement recorded in sqlite_master."""
    row = op.get_bind().execute(
        sa.text("SELECT sql FROM sqlite_master WHERE type='table' AND name=:t"),
        {"t": table},
    ).fetchone()
    return row[0] if row else ""


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text("PRAGMA foreign_keys=OFF"))

    # SQLite auto-commits each DDL statement, so an earlier failed run of
    # this migration can leave partial DDL behind (e.g. a column added but
    # the version stamp never applied). Guard every additive step against
    # that state so the migration is safe to re-run.

    # --- users.ha_notify_service ---------------------------------------------
    # Nullable: NULL = "use the global HASettings.notify_service fallback".
    if not _has_column("users", "ha_notify_service"):
        op.add_column("users", sa.Column("ha_notify_service", sa.Text(), nullable=True))

    # --- user_notification_prefs ---------------------------------------------
    if not _has_table("user_notification_prefs"):
        op.create_table(
            "user_notification_prefs",
            sa.Column("id", sa.INTEGER(), primary_key=True),
            sa.Column(
                "user_id",
                sa.INTEGER(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("resource_type", sa.Text(), nullable=False),
            sa.Column("resource_id", sa.INTEGER(), nullable=False),
            sa.Column(
                "enabled", sa.INTEGER(), nullable=False, server_default=sa.text("1")
            ),
            sa.CheckConstraint("resource_type IN ('enclosure','reptile')"),
            sa.CheckConstraint("enabled IN (0,1)"),
            sa.UniqueConstraint("user_id", "resource_type", "resource_id"),
        )

    # Indexes are created unconditionally (guarded) rather than inside the
    # create_table branch above: the table may pre-exist from an earlier
    # partial run or from Base.metadata.create_all, in which case the
    # create_table branch is skipped and the indexes would never appear.
    if not _has_index("user_notification_prefs", "idx_user_notification_prefs_user"):
        op.create_index(
            "idx_user_notification_prefs_user",
            "user_notification_prefs",
            ["user_id"],
        )
    if not _has_index(
        "user_notification_prefs", "idx_user_notification_prefs_resource"
    ):
        op.create_index(
            "idx_user_notification_prefs_resource",
            "user_notification_prefs",
            ["resource_type", "resource_id"],
        )

    # The enabled column may already be present from a partial run.
    if not _has_column("user_notification_prefs", "enabled"):
        op.add_column(
            "user_notification_prefs",
            sa.Column(
                "enabled", sa.INTEGER(), nullable=False, server_default=sa.text("1")
            ),
        )

    # --- feedings.accepted check constraint ----------------------------------
    # SQLite has no ALTER TABLE ... DROP CONSTRAINT, so widening the CHECK
    # requires the 12-step table rebuild. Guard on the recorded DDL: if the
    # live table already allows 'regurgitated' the rebuild is a no-op, which
    # also makes a partially-failed prior run safe to re-run (drop any
    # leftover feedings_new first).
    if "regurgitated" not in _table_sql("feedings"):
        op.execute("DROP TABLE IF EXISTS feedings_new")
        op.execute(
            """
            CREATE TABLE feedings_new (
                id INTEGER PRIMARY KEY,
                reptile_id INTEGER NOT NULL REFERENCES reptiles(id) ON DELETE CASCADE,
                feeder_size_id INTEGER REFERENCES feeder_sizes(id) ON DELETE SET NULL,
                count INTEGER DEFAULT 1 NOT NULL,
                accepted TEXT DEFAULT 'accepted' NOT NULL,
                feed_type TEXT,
                assisted BOOLEAN DEFAULT 0 NOT NULL,
                notes TEXT,
                user_id INTEGER REFERENCES users(id),
                fed_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')) NOT NULL,
                CHECK (count > 0),
                CHECK (accepted IN ('accepted','refused','regurgitated')),
                CHECK (feed_type IN ('frozen_thawed','live','other'))
            )
            """
        )
        op.execute(
            """
            INSERT INTO feedings_new (
                id, reptile_id, feeder_size_id, count, accepted, feed_type,
                assisted, notes, user_id, fed_at
            )
            SELECT
                id, reptile_id, feeder_size_id, count, accepted, feed_type,
                assisted, notes, user_id, fed_at
            FROM feedings
            """
        )
        op.execute("DROP TABLE feedings")
        op.execute("ALTER TABLE feedings_new RENAME TO feedings")
        # Recreate the indexes that lived on the old table.
        op.execute(
            """
            CREATE INDEX idx_feedings_reptile_time
            ON feedings (reptile_id, fed_at DESC)
            """
        )
        op.execute(
            """
            CREATE INDEX idx_feedings_time ON feedings (fed_at DESC)
            """
        )


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    if _has_table("user_notification_prefs"):
        op.drop_table("user_notification_prefs")

    if _has_column("users", "ha_notify_service"):
        op.drop_column("users", "ha_notify_service")

    # Note: the feedings rebuild is intentionally not reversed. Dropping the
    # 'regurgitated' value would reject existing rows that already use it,
    # and downgrades are not part of the normal flow.

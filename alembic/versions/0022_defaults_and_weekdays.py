"""Default feeder on reptiles + weekday-restricted schedules

Two additive changes for the pre-v1.0 polish pass:

- ``reptiles.default_feeder_size_id`` / ``reptiles.default_feeder_qty``:
  the feeder size (and default prey count) the feeding form prefills for a
  reptile. SET NULL when the size is deleted so the profile degrades to
  "no default" instead of losing the animal.
- ``schedules.days_of_week``: comma-separated ISO weekday numbers
  (0=Monday..6=Sunday). NULL or empty means every day; when set, due
  dates roll forward to the next allowed weekday instead of landing on
  weekends.

Revision ID: 0022_defaults_and_weekdays
Revises: 0021_push_subscriptions
Create Date: 2026-12-13

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0022_defaults_and_weekdays"
down_revision: Union[str, None] = "0021_push_subscriptions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    """True if ``column`` already exists on ``table`` in the live schema."""
    rows = op.get_bind().execute(sa.text(f"PRAGMA table_info({table})")).fetchall()
    return any(row[1] == column for row in rows)


def upgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    # SQLite auto-commits each DDL statement, so an earlier failed run can
    # leave partial DDL behind — guard every additive step so the migration
    # is safe to re-run.
    if not _has_column("reptiles", "default_feeder_size_id"):
        # No ForeignKey clause: SQLite's ALTER TABLE ADD COLUMN cannot carry
        # constraint clauses (Alembic raises NotImplementedError) — same as
        # 0008_keeper_ownership. The FK is enforced at the ORM level.
        op.add_column(
            "reptiles",
            sa.Column("default_feeder_size_id", sa.INTEGER(), nullable=True),
        )
    if not _has_column("reptiles", "default_feeder_qty"):
        op.add_column(
            "reptiles",
            sa.Column("default_feeder_qty", sa.INTEGER(), nullable=True),
        )
    if not _has_column("schedules", "days_of_week"):
        op.add_column(
            "schedules",
            sa.Column("days_of_week", sa.Text(), nullable=True),
        )


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    if _has_column("reptiles", "default_feeder_size_id"):
        op.drop_column("reptiles", "default_feeder_size_id")
    if _has_column("reptiles", "default_feeder_qty"):
        op.drop_column("reptiles", "default_feeder_qty")
    if _has_column("schedules", "days_of_week"):
        op.drop_column("schedules", "days_of_week")
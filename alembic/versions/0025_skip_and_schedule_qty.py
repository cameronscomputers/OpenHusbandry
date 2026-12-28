"""Task skipping + per-schedule default feeder qty

Three additive changes for the pre-v1.0 polish pass:

- ``schedules.default_feeder_qty``: a feeding schedule can carry its own
  default prey count. The quick-log feeding form prefills with it when
  set, otherwise falling back to the existing behavior (last logged
  quantity, or 1) — the animal's own defaults keep working as before.
- ``schedule_runs.skipped`` / ``schedule_runs.note``: a due cycle can be
  *skipped* instead of completed — the run row still closes the cycle
  (so the due date advances and the overdue alert resolves) but no
  Feeding/Event record is written, and an optional note explains why.

Revision ID: 0025_skip_and_schedule_qty
Revises: 0024_user_theme
Create Date: 2026-12-19

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0025_skip_and_schedule_qty"
down_revision: Union[str, None] = "0024_user_theme"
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
    # is safe to re-run (same as 0022).
    if not _has_column("schedules", "default_feeder_qty"):
        op.add_column(
            "schedules",
            sa.Column("default_feeder_qty", sa.INTEGER(), nullable=True),
        )
    if not _has_column("schedule_runs", "skipped"):
        op.add_column(
            "schedule_runs",
            sa.Column(
                "skipped", sa.Boolean(), nullable=False, server_default=sa.text("0")
            ),
        )
    if not _has_column("schedule_runs", "note"):
        op.add_column("schedule_runs", sa.Column("note", sa.Text(), nullable=True))


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    if _has_column("schedule_runs", "note"):
        op.drop_column("schedule_runs", "note")
    if _has_column("schedule_runs", "skipped"):
        op.drop_column("schedule_runs", "skipped")
    if _has_column("schedules", "default_feeder_qty"):
        op.drop_column("schedules", "default_feeder_qty")
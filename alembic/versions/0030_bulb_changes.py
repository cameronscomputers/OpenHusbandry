"""Manual bulb-change logging and per-enclosure lamp configuration

Two new tables (plain ``create_table`` — nothing to rebuild):

``enclosure_lamps`` — which lamps an enclosure has, each optionally linked
to a bulb size (a consumable feeder item's size, e.g. "T5 HO 6% 24W").
Used by the quick-actions bulb-change card to pick enclosure → lamp → date.

``bulb_changes`` — one row per logged bulb change (manual, from the
enclosure detail page or quick actions). ``occurred_at`` is a full UTC
instant (the selected local date stored as local midnight, same convention
as ``schedules.next_due_at``) so manual changes sort chronologically in
the dashboard's recent-activity feed. Stock deduction (when the bulb size
is tracked) happens at insert time, mirroring the schedule-done bulb
branch — the table itself just records the change.

Revision ID: 0030_bulb_changes
Revises: 0029_restock_flag
Create Date: 2026-12-20

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0030_bulb_changes"
down_revision: Union[str, None] = "0029_restock_flag"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UTC_NOW = "(strftime('%Y-%m-%dT%H:%M:%fZ','now'))"


def _has_table(table: str) -> bool:
    rows = op.get_bind().execute(
        sa.text("SELECT name FROM sqlite_master WHERE type='table' AND name=:n"),
        {"n": table},
    ).fetchall()
    return bool(rows)


def upgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    # Guarded so a partially-applied earlier run can be re-run safely.
    if not _has_table("enclosure_lamps"):
        op.create_table(
            "enclosure_lamps",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "enclosure_id",
                sa.Integer(),
                sa.ForeignKey("enclosures.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("name", sa.Text(), nullable=False),
            sa.Column(
                "bulb_size_id",
                sa.Integer(),
                sa.ForeignKey("feeder_sizes.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column(
                "created_at",
                sa.Text(),
                nullable=False,
                server_default=sa.text(UTC_NOW),
            ),
            sa.UniqueConstraint("enclosure_id", "name"),
        )

    if not _has_table("bulb_changes"):
        op.create_table(
            "bulb_changes",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "enclosure_id",
                sa.Integer(),
                sa.ForeignKey("enclosures.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "bulb_size_id",
                sa.Integer(),
                sa.ForeignKey("feeder_sizes.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("occurred_at", sa.Text(), nullable=False),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column(
                "created_at",
                sa.Text(),
                nullable=False,
                server_default=sa.text(UTC_NOW),
            ),
        )
        op.create_index(
            "idx_bulb_changes_enclosure",
            "bulb_changes",
            ["enclosure_id", sa.text("occurred_at DESC")],
        )


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    if _has_table("bulb_changes"):
        op.drop_index("idx_bulb_changes_enclosure", table_name="bulb_changes")
        op.drop_table("bulb_changes")
    if _has_table("enclosure_lamps"):
        op.drop_table("enclosure_lamps")

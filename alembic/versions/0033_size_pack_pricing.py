"""Per-size pack pricing — pack size/cost and optional unit cost

Each feeder size can now carry a price, recorded either as a pack
(``pack_size`` units for ``pack_cost`` dollars) or as a bare per-unit
``unit_cost``. The per-unit price shown around the app (consumable cards,
shopping-list line costs and the estimated cart total) is derived from
whichever is set — nothing is stored twice. All three columns are nullable
and purely optional; existing rows are unaffected.

Revision ID: 0033_size_pack_pricing
Revises: 0032_size_restock
Create Date: 2026-12-28

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0033_size_pack_pricing"
down_revision: Union[str, None] = "0032_size_restock"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    """True if ``column`` already exists on ``table`` in the live schema."""
    rows = op.get_bind().execute(sa.text(f"PRAGMA table_info({table})")).fetchall()
    return any(row[1] == column for row in rows)


def upgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    # SQLite auto-commits each DDL statement, so an earlier failed run can
    # leave partial DDL behind — guard the additive steps so the migration
    # is safe to re-run (same as 0029/0032).
    if not _has_column("feeder_sizes", "pack_size"):
        op.add_column(
            "feeder_sizes",
            sa.Column("pack_size", sa.Integer(), nullable=True),
        )
    if not _has_column("feeder_sizes", "pack_cost"):
        op.add_column(
            "feeder_sizes",
            sa.Column("pack_cost", sa.Float(), nullable=True),
        )
    if not _has_column("feeder_sizes", "unit_cost"):
        op.add_column(
            "feeder_sizes",
            sa.Column("unit_cost", sa.Float(), nullable=True),
        )


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    # Drop in reverse-add order; SQLite can't drop columns inside a
    # transaction alongside the FK pragma, so rebuild-free drops only.
    for column in ("unit_cost", "pack_cost", "pack_size"):
        if _has_column("feeder_sizes", column):
            op.drop_column("feeder_sizes", column)
"""Backfill implicit "Standard" sizes for untracked feeder items.

Revision ID: 0019_backfill_untracked_sizes
Revises: 0018_feeder_size_archive
Create Date: 2026-12-12

Untracked consumables (powdered diets, supplements) created before
_ensure_default_size() landed have no feeder_sizes rows at all, so they
never appear in the feeding/schedule dropdowns or anywhere else sizes
drive the UI. Insert the same implicit "Standard" size + zero-quantity
stock row the application code creates for new untracked feeders.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0019_backfill_untracked_sizes"
down_revision: str | None = "0018_feeder_size_archive"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    item_ids = [
        row[0]
        for row in bind.execute(
            sa.text(
                "SELECT i.id FROM feeder_items i "
                "WHERE i.track_inventory = 0 "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM feeder_sizes s WHERE s.feeder_item_id = i.id"
                ")"
            )
        ).fetchall()
    ]
    for item_id in item_ids:
        result = bind.execute(
            sa.text(
                "INSERT INTO feeder_sizes "
                "(feeder_item_id, name, sort_order, is_archived) "
                "VALUES (:item_id, 'Standard', 1, 0)"
            ),
            {"item_id": item_id},
        )
        size_id = bind.execute(sa.text("SELECT last_insert_rowid()")).scalar()
        bind.execute(
            sa.text(
                "INSERT INTO feeder_stock (feeder_size_id, quantity, low_stock_at) "
                "VALUES (:size_id, 0, 5)"
            ),
            {"size_id": size_id},
        )


def downgrade() -> None:
    # The backfilled rows are indistinguishable from app-created ones, and
    # removing them would hide the feeders again — intentionally a no-op.
    pass
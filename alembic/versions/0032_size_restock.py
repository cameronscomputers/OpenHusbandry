"""Per-size restock flag — buy-as-needed moves from item to size level

The "Restock suggestions" toggle and the "Low stock at" threshold now live
per size: each feeder size decides independently whether it gets shopping-
list suggestions and low-stock alerts. Existing sizes inherit their item's
setting so nothing changes silently.

Revision ID: 0032_size_restock
Revises: 0031_bulb_quantity
Create Date: 2026-12-20

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0032_size_restock"
down_revision: Union[str, None] = "0031_bulb_quantity"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    """True if ``column`` already exists on ``table`` in the live schema."""
    rows = op.get_bind().execute(sa.text(f"PRAGMA table_info({table})")).fetchall()
    return any(row[1] == column for row in rows)


def upgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    # SQLite auto-commits each DDL statement, so an earlier failed run can
    # leave partial DDL behind — guard the additive step so the migration
    # is safe to re-run (same as 0029).
    if not _has_column("feeder_sizes", "restock"):
        op.add_column(
            "feeder_sizes",
            sa.Column(
                "restock",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("1"),
            ),
        )

    # Inherit the item's setting so existing behavior is preserved.
    op.execute(
        """
        UPDATE feeder_sizes
        SET restock = (
            SELECT COALESCE(i.restock, 1) FROM feeder_items i
            WHERE i.id = feeder_sizes.feeder_item_id
        )
        """
    )


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    if _has_column("feeder_sizes", "restock"):
        op.drop_column("feeder_sizes", "restock")
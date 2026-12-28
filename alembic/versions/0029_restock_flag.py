"""Feeder items get a "restock" (buy-as-needed) flag

``feeder_items.restock``: default 1 = current behaviour (low-stock
thresholds drive automatic shopping-list suggestions and low-stock
alerts). When set to 0 the item is buy-as-needed: it keeps its sizes and
on-hand quantity display, and a due bulb-replacement cycle still puts it
on the shopping list — but it gets no automatic low-stock cart entries
and no low-stock alerts.

Revision ID: 0029_restock_flag
Revises: 0028_stock_movement_replacement
Create Date: 2026-12-20

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0029_restock_flag"
down_revision: Union[str, None] = "0028_stock_movement_replacement"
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
    # is safe to re-run (same as 0022/0026).
    if not _has_column("feeder_items", "restock"):
        op.add_column(
            "feeder_items",
            sa.Column(
                "restock",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("1"),
            ),
        )


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    if _has_column("feeder_items", "restock"):
        op.drop_column("feeder_items", "restock")

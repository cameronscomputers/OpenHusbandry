"""Feeder size max stock and per-user shopping order-qty overrides

Adds max_stock (nullable INTEGER) to feeder_stock: the "restock up to"
target for a size. NULL means unset, in which case the shopping list and
Mark Restocked fall back to the legacy low_stock_at behavior. Creates the
shopping_qty_overrides table (composite PK on user + feeder size) so each
keeper can pin a custom order quantity on auto-listed sizes, independent
of any manual shopping-list item that may reference the same size.

Revision ID: 0010_shopping_order_qty
Revises: 0009_feeder_shopping_list
Create Date: 2026-12-05

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0010_shopping_order_qty"
down_revision: Union[str, None] = "0009_feeder_shopping_list"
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


def upgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    # SQLite auto-commits each DDL statement, so an earlier failed run of
    # this migration can leave partial DDL behind (e.g. a column added but
    # the version stamp never applied). Guard every additive step against
    # that state so the migration is safe to re-run.
    if not _has_column("feeder_stock", "max_stock"):
        # Nullable: NULL = "no target set" = legacy low_stock_at behavior.
        op.add_column("feeder_stock", sa.Column("max_stock", sa.INTEGER(), nullable=True))

    # --- shopping_qty_overrides ----------------------------------------------
    if not _has_table("shopping_qty_overrides"):
        op.create_table(
            "shopping_qty_overrides",
            sa.Column(
                "user_id",
                sa.INTEGER(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column(
                "feeder_size_id",
                sa.INTEGER(),
                sa.ForeignKey("feeder_sizes.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column("qty", sa.INTEGER(), nullable=False),
            sa.CheckConstraint("qty > 0"),
        )
    # No extra index: the composite PK (user_id, feeder_size_id) already
    # covers user_id lookups.


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    if _has_table("shopping_qty_overrides"):
        op.drop_table("shopping_qty_overrides")

    if _has_column("feeder_stock", "max_stock"):
        op.drop_column("feeder_stock", "max_stock")

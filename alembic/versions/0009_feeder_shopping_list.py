"""Feeder shopping list, supplier tracking, and last restock dates

Adds supplier (Text) and last_restocked_at (Text, UTC) to feeder_sizes,
backfilling last_restocked_at from each size's most recent 'restock'
movement in stock_movements. Creates the shopping_list_items table for
per-keeper shopping lists: an item may reference a feeder size (which is
then auto-listed when it runs low) or be a free-form custom entry.

Revision ID: 0009_feeder_shopping_list
Revises: 0008_keeper_ownership
Create Date: 2026-12-04

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0009_feeder_shopping_list"
down_revision: Union[str, None] = "0008_keeper_ownership"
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
    """True if index ``index`` already exists on ``table``."""
    rows = op.get_bind().execute(sa.text(f"PRAGMA index_list({table})")).fetchall()
    return any(name == index for name in rows)


def upgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    # SQLite auto-commits each DDL statement, so an earlier failed run of
    # this migration can leave partial DDL behind (e.g. a column added but
    # the version stamp never applied). Guard every additive step against
    # that state so the migration is safe to re-run.
    if not _has_column("feeder_sizes", "supplier"):
        # Plain column: SQLite's ALTER TABLE ADD COLUMN cannot carry FK
        # clauses (see 0008_keeper_ownership). Free-text, no constraint.
        op.add_column(
            "feeder_sizes", sa.Column("supplier", sa.Text(), nullable=True)
        )
    if not _has_column("feeder_sizes", "last_restocked_at"):
        op.add_column(
            "feeder_sizes",
            sa.Column("last_restocked_at", sa.Text(), nullable=True),
        )
    # Backfill last_restocked_at from history. NULL-guarded so a re-run
    # cannot clobber a value the app has already written.
    op.execute(
        """
        UPDATE feeder_sizes
        SET last_restocked_at = (
            SELECT MAX(sm.created_at)
            FROM stock_movements sm
            WHERE sm.feeder_size_id = feeder_sizes.id
              AND sm.reason = 'restock'
        )
        WHERE last_restocked_at IS NULL
          AND EXISTS (
              SELECT 1 FROM stock_movements sm
              WHERE sm.feeder_size_id = feeder_sizes.id
                AND sm.reason = 'restock'
          )
        """
    )

    # --- shopping_list_items ------------------------------------------------
    if not _has_table("shopping_list_items"):
        op.create_table(
            "shopping_list_items",
            sa.Column("id", sa.INTEGER(), primary_key=True),
            sa.Column(
                "owner_id",
                sa.INTEGER(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "feeder_size_id",
                sa.INTEGER(),
                sa.ForeignKey("feeder_sizes.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("custom_name", sa.Text(), nullable=True),
            sa.Column("supplier", sa.Text(), nullable=True),
            sa.Column(
                "desired_qty",
                sa.INTEGER(),
                server_default=sa.text("1"),
                nullable=False,
            ),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column(
                "purchased",
                sa.Boolean(),
                server_default=sa.text("0"),
                nullable=False,
            ),
            sa.Column(
                "created_at",
                sa.Text(),
                # Parenthesize: SQLite requires function-call DEFAULTs in parens
                server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ','now'))"),
                nullable=False,
            ),
        )
    if not _has_index("shopping_list_items", "idx_shopping_list_items_owner"):
        op.create_index(
            "idx_shopping_list_items_owner",
            "shopping_list_items",
            ["owner_id"],
        )
    if not _has_index("shopping_list_items", "idx_shopping_list_items_purchased"):
        op.create_index(
            "idx_shopping_list_items_purchased",
            "shopping_list_items",
            ["purchased"],
        )


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    if _has_index("shopping_list_items", "idx_shopping_list_items_purchased"):
        op.drop_index(
            "idx_shopping_list_items_purchased", table_name="shopping_list_items"
        )
    if _has_index("shopping_list_items", "idx_shopping_list_items_owner"):
        op.drop_index("idx_shopping_list_items_owner", table_name="shopping_list_items")
    if _has_table("shopping_list_items"):
        op.drop_table("shopping_list_items")

    op.drop_column("feeder_sizes", "last_restocked_at")
    op.drop_column("feeder_sizes", "supplier")

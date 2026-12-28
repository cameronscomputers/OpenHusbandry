"""Manual shopping-list items get their own storage location

``shopping_list_items.location``: a free-form storage location for manual
entries, so they can be filed under a location group (and filtered by it)
instead of always landing in "Unspecified". Linked entries keep showing the
feeder item's ``storage_location`` — this column only applies to entries
with no live feeder-size link.

Revision ID: 0026_shopping_item_location
Revises: 0025_skip_and_schedule_qty
Create Date: 2026-12-19

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0026_shopping_item_location"
down_revision: Union[str, None] = "0025_skip_and_schedule_qty"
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
    if not _has_column("shopping_list_items", "location"):
        op.add_column(
            "shopping_list_items",
            sa.Column("location", sa.Text(), nullable=True),
        )


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    if _has_column("shopping_list_items", "location"):
        op.drop_column("shopping_list_items", "location")
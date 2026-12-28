"""bulb_changes.quantity — bulbs replaced per logged change

A single bulb change can replace several bulbs at once (e.g. two T5s in a
fixture). ``quantity`` defaults to 1 so existing rows mean "one bulb". The
manual stock deduction at insert time uses it: qty bulbs are taken from the
bulb size's on-hand stock.

Revision ID: 0031_bulb_quantity
Revises: 0030_bulb_changes
Create Date: 2026-12-20

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0031_bulb_quantity"
down_revision: Union[str, None] = "0030_bulb_changes"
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
    if not _has_column("bulb_changes", "quantity"):
        op.add_column(
            "bulb_changes",
            sa.Column(
                "quantity",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("1"),
            ),
        )


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    if _has_column("bulb_changes", "quantity"):
        op.drop_column("bulb_changes", "quantity")
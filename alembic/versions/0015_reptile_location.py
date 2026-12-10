"""Reptile-level location

Adds reptiles.location (TEXT, nullable): a free-text where-the-animal-lives
field (room, shelf, garage...) that is independent of the enclosure's own
location. It also applies to reptiles without an enclosure.

Revision ID: 0015_reptile_location
Revises: 0014_share_ha_sensor
Create Date: 2026-12-09

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0015_reptile_location"
down_revision: Union[str, None] = "0014_share_ha_sensor"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    """True if ``column`` already exists on ``table`` in the live schema."""
    rows = op.get_bind().execute(sa.text(f"PRAGMA table_info({table})")).fetchall()
    return any(row[1] == column for row in rows)


def upgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    # SQLite auto-commits each DDL statement, so an earlier failed run of
    # this migration can leave partial DDL behind (the column added but the
    # version stamp never applied). Guard the additive step against that.
    if not _has_column("reptiles", "location"):
        op.add_column("reptiles", sa.Column("location", sa.Text(), nullable=True))


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    if _has_column("reptiles", "location"):
        op.drop_column("reptiles", "location")
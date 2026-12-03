"""Polish — editable display name for HA entity mappings

Adds a nullable display_name to ha_entity_mappings so each mapped sensor
can be labeled on tiles, detail pages and chart titles without renaming
the HA entity. Falls back to an entity-id-derived label when NULL.

Revision ID: 0007_ha_display_name
Revises: 0006_ha_history
Create Date: 2026-12-02

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0007_ha_display_name"
down_revision: Union[str, None] = "0006_ha_history"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "ha_entity_mappings", sa.Column("display_name", sa.Text(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("ha_entity_mappings", "display_name")

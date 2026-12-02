"""M6 — HA 7-day history cache for sparklines

Adds ha_history: short cached windows of sensor history (one row per
numeric HA state, keyed by entity + started_at) so the enclosure detail
sparklines render from SQLite and page loads never call HA. The scheduler's
background job fills it in ~20-entity chunks over a 7-day window and prunes
rows older than 7 days; the full history always stays in Home Assistant.

Revision ID: 0006_ha_history
Revises: 0005_m6_ha
Create Date: 2026-12-02

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0006_ha_history"
down_revision: Union[str, None] = "0005_m6_ha"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ha_history",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("entity_id", sa.Text(), nullable=False),
        sa.Column("started_at", sa.Text(), nullable=False),
        sa.Column("value", sa.Float(), nullable=False),
        # The UNIQUE constraint is what the scheduler upserts against
        # (ON CONFLICT (entity_id, started_at)) and also serves as the
        # composite lookup index for sparkline queries.
        sa.UniqueConstraint("entity_id", "started_at"),
    )
    op.create_index("idx_ha_history_entity_started", "ha_history", ["entity_id", "started_at"])


def downgrade() -> None:
    op.drop_index("idx_ha_history_entity_started", table_name="ha_history")
    op.drop_table("ha_history")

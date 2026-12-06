"""Alert-level silence flag

Adds alerts.silenced (BOOLEAN, default 0): a per-alert mute. The alert
stays open on the dashboard and the alert page, but the scheduler skips
its Home Assistant push fan-out while silenced. Low-stock alerts are the
primary use case — they are room-wide, so the per-resource
user_notification_prefs mute does not apply to them.

Revision ID: 0012_alert_silenced
Revises: 0011_ha_notify_and_prefs
Create Date: 2026-12-06

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0012_alert_silenced"
down_revision: Union[str, None] = "0011_ha_notify_and_prefs"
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
    if not _has_column("alerts", "silenced"):
        op.add_column(
            "alerts",
            sa.Column("silenced", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        )


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    if _has_column("alerts", "silenced"):
        op.drop_column("alerts", "silenced")

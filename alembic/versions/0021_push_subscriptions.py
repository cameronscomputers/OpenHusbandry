"""Web Push subscriptions (v1.2.0)

Creates push_subscriptions: one row per browser/device that opted into Web
Push notifications (endpoint URL + the p256dh/auth key material the push
service needs to encrypt a payload). Scoped per user so each keeper manages
their own devices; the endpoint is unique so re-subscribing the same browser
refreshes the row instead of stacking duplicates.

Revision ID: 0021_push_subscriptions
Revises: 0020_share_schedule
Create Date: 2026-12-12

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0021_push_subscriptions"
down_revision: Union[str, None] = "0020_share_schedule"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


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

    # SQLite auto-commits each DDL statement, so guard every additive step
    # so the migration is safe to re-run after a partial failure.
    if not _has_table("push_subscriptions"):
        op.create_table(
            "push_subscriptions",
            sa.Column("id", sa.INTEGER(), primary_key=True),
            sa.Column(
                "user_id",
                sa.INTEGER(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("endpoint", sa.Text(), nullable=False, unique=True),
            sa.Column("p256dh", sa.Text(), nullable=False),
            sa.Column("auth", sa.Text(), nullable=False),
            sa.Column("device_label", sa.Text(), nullable=True),
            sa.Column(
                "created_at",
                sa.Text(),
                # Parenthesize: SQLite requires function-call DEFAULTs in parens
                server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ','now'))"),
                nullable=False,
            ),
        )
    if not _has_index("push_subscriptions", "idx_push_subscriptions_user"):
        op.create_index(
            "idx_push_subscriptions_user",
            "push_subscriptions",
            ["user_id"],
        )


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    if _has_index("push_subscriptions", "idx_push_subscriptions_user"):
        op.drop_index(
            "idx_push_subscriptions_user", table_name="push_subscriptions"
        )
    if _has_table("push_subscriptions"):
        op.drop_table("push_subscriptions")
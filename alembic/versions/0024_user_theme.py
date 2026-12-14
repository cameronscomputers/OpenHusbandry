"""Per-user UI theme preference

Adds users.theme ('light' / 'dark' / 'system', default 'system') so each
account follows the keeper across devices. The value is validated in the
app (profile form + /theme cycle endpoint); SQLite has no way to add a
CHECK constraint without a full table rebuild, which isn't worth it here.

Revision ID: 0024_user_theme
Revises: 0023_due_local_midnight
Create Date: 2026-12-14

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0024_user_theme"
down_revision: Union[str, None] = "0023_due_local_midnight"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    """True if ``column`` already exists on ``table`` in the live schema."""
    rows = op.get_bind().execute(sa.text(f"PRAGMA table_info({table})")).fetchall()
    return any(row[1] == column for row in rows)


def upgrade() -> None:
    # Guarded like 0011: a previously failed run may have added the column
    # without stamping the revision.
    if not _has_column("users", "theme"):
        op.add_column(
            "users",
            sa.Column(
                "theme",
                sa.Text(),
                nullable=False,
                server_default=sa.text("'system'"),
            ),
        )


def downgrade() -> None:
    if _has_column("users", "theme"):
        op.drop_column("users", "theme")

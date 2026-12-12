"""Add is_archived to feeder_sizes.

Revision ID: 0018_feeder_size_archive
Revises: 0017_feeder_management
Create Date: 2026-12-12

Individual feeder sizes can now be archived (or deleted) independently of
their parent feeder item. Archived sizes stay attached to historical
feeding/schedule rows for reporting, but drop out of the active
feeding/schedule/shopping-list dropdowns. Mirrors the defensive
re-runnable style of 0017.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0018_feeder_size_archive"
down_revision: str | None = "0017_feeder_management"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _has_column(table: str, column: str) -> bool:
    """True if ``column`` already exists on ``table``."""
    rows = op.get_bind().execute(sa.text(f"PRAGMA table_info({table})")).fetchall()
    return any(row[1] == column for row in rows)


def upgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")
    if not _has_column("feeder_sizes", "is_archived"):
        op.add_column(
            "feeder_sizes",
            sa.Column(
                "is_archived",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("0"),
            ),
        )
    op.execute("PRAGMA foreign_keys=ON")


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")
    if _has_column("feeder_sizes", "is_archived"):
        # SQLite can't drop columns on very old versions, but modern builds
        # support it; keep the same guard so re-runs are safe.
        op.drop_column("feeder_sizes", "is_archived")
    op.execute("PRAGMA foreign_keys=ON")
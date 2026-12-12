"""Feeder management upgrades (v1.1.0 Pass 2)

Adds feeder_items.is_archived / track_inventory / needs_restock, and rebuilds
feeder_items to drop the old ``category IN ('rodent','roach','insect','worm',
'other')`` CHECK constraint — v1.1.0 allows free-text categories with preset
suggestions (Mouse, Rat, Roach, Cricket, Worm, Quail, Chick, Powdered Diet,
Supplement, Other). SQLite can't drop a named CHECK constraint in place, so
the table is rebuilt (old rows are copied verbatim; their legacy category
values remain valid free text).

Revision ID: 0017_feeder_management
Revises: 0016_password_reset_otp
Create Date: 2026-12-12

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0017_feeder_management"
down_revision: Union[str, None] = "0016_password_reset_otp"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NEW_COLUMNS = (
    ("is_archived", sa.Boolean(), sa.text("0")),
    ("track_inventory", sa.Boolean(), sa.text("1")),
    ("needs_restock", sa.Boolean(), sa.text("0")),
)


def _has_table(table: str) -> bool:
    """True if ``table`` already exists in the live schema."""
    insp = sa.inspect(op.get_bind())
    return table in insp.get_table_names() + insp.get_view_names()


def _has_column(table: str, column: str) -> bool:
    """True if ``column`` already exists on ``table``."""
    rows = op.get_bind().execute(sa.text(f"PRAGMA table_info({table})")).fetchall()
    return any(row[1] == column for row in rows)


def _table_ddl(table: str) -> str:
    row = op.get_bind().execute(
        sa.text("SELECT sql FROM sqlite_master WHERE type='table' AND name=:n"),
        {"n": table},
    ).fetchone()
    return row[0] if row else ""


def upgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    # Additive first, so a partial earlier run can be re-run safely.
    for name, coltype, default in _NEW_COLUMNS:
        if not _has_column("feeder_items", name):
            op.add_column(
                "feeder_items",
                sa.Column(name, coltype, server_default=default, nullable=False),
            )

    # Rebuild only while the legacy CHECK constraint is still in the DDL.
    if "rodent" not in _table_ddl("feeder_items"):
        op.execute("PRAGMA foreign_keys=ON")
        return

    op.create_table(
        "feeder_items_new",
        sa.Column("id", sa.INTEGER(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "category", sa.Text(), server_default=sa.text("'other'"), nullable=False
        ),
        sa.Column("owner_id", sa.INTEGER(),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("storage_location", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("1"),
                  nullable=False),
        sa.Column("is_archived", sa.Boolean(), server_default=sa.text("0"),
                  nullable=False),
        sa.Column("track_inventory", sa.Boolean(), server_default=sa.text("1"),
                  nullable=False),
        sa.Column("needs_restock", sa.Boolean(), server_default=sa.text("0"),
                  nullable=False),
        sa.Column(
            "created_at", sa.Text(),
            server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ','now'))"),
            nullable=False,
        ),
        sa.UniqueConstraint("name"),
    )
    op.execute(
        """
        INSERT INTO feeder_items_new
            (id, name, category, owner_id, storage_location, is_active,
             is_archived, track_inventory, needs_restock, created_at)
        SELECT id, name, category, owner_id, storage_location, is_active,
               is_archived, track_inventory, needs_restock, created_at
        FROM feeder_items
        """
    )
    op.drop_table("feeder_items")
    op.rename_table("feeder_items_new", "feeder_items")
    op.execute("PRAGMA foreign_keys=ON")


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    # Restore the legacy CHECK by rebuilding; categories outside the old set
    # (introduced by v1.1.0) fall back to 'other'.
    if _has_table("feeder_items"):
        op.execute(
            "UPDATE feeder_items SET category = 'other' "
            "WHERE category NOT IN ('rodent','roach','insect','worm','other')"
        )
        ddl = _table_ddl("feeder_items")
        if "rodent" not in ddl:
            op.create_table(
                "feeder_items_old",
                sa.Column("id", sa.INTEGER(), primary_key=True),
                sa.Column("name", sa.Text(), nullable=False),
                sa.Column("category", sa.Text(), server_default=sa.text("'other'"),
                          nullable=False),
                sa.Column("owner_id", sa.INTEGER(),
                          sa.ForeignKey("users.id", ondelete="SET NULL"),
                          nullable=True),
                sa.Column("storage_location", sa.Text(), nullable=True),
                sa.Column("is_active", sa.Boolean(), server_default=sa.text("1"),
                          nullable=False),
                sa.Column(
                    "created_at", sa.Text(),
                    server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ','now'))"),
                    nullable=False,
                ),
                sa.UniqueConstraint("name"),
                sa.CheckConstraint(
                    "category IN ('rodent','roach','insect','worm','other')"
                ),
            )
            op.execute(
                """
                INSERT INTO feeder_items_old
                    (id, name, category, owner_id, storage_location, is_active,
                     created_at)
                SELECT id, name, category, owner_id, storage_location, is_active,
                       created_at
                FROM feeder_items
                """
            )
            op.drop_table("feeder_items")
            op.rename_table("feeder_items_old", "feeder_items")
    op.execute("PRAGMA foreign_keys=ON")
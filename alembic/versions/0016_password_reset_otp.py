"""Password-reset OTPs and admin-editable email settings (v1.1.0)

Creates password_reset_otps (one-shot hashed 6-digit codes for the
forgot-password flow) and email_settings (singleton SMTP config row,
password Fernet-encrypted at rest like the HA token; empty host falls back
to the SMTP_* environment variables).

Revision ID: 0016_password_reset_otp
Revises: 0015_reptile_location
Create Date: 2026-12-12

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0016_password_reset_otp"
down_revision: Union[str, None] = "0015_reptile_location"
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

    # SQLite auto-commits each DDL statement, so an earlier failed run of
    # this migration can leave partial DDL behind. Guard every additive step
    # so the migration is safe to re-run.

    # --- password_reset_otps ---------------------------------------------
    if not _has_table("password_reset_otps"):
        op.create_table(
            "password_reset_otps",
            sa.Column("id", sa.INTEGER(), primary_key=True),
            sa.Column(
                "user_id",
                sa.INTEGER(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("otp_hash", sa.Text(), nullable=False),
            sa.Column("expires_at", sa.Text(), nullable=False),
            sa.Column(
                "attempts",
                sa.INTEGER(),
                server_default=sa.text("0"),
                nullable=False,
            ),
            sa.Column(
                "created_at",
                sa.Text(),
                # Parenthesize: SQLite requires function-call DEFAULTs in parens
                server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ','now'))"),
                nullable=False,
            ),
        )
    if not _has_index("password_reset_otps", "idx_password_reset_otps_user"):
        op.create_index(
            "idx_password_reset_otps_user",
            "password_reset_otps",
            ["user_id"],
        )

    # --- email_settings (singleton, id=1) ----------------------------------
    if not _has_table("email_settings"):
        op.create_table(
            "email_settings",
            sa.Column("id", sa.INTEGER(), primary_key=True),
            sa.Column("host", sa.Text(), nullable=True),
            sa.Column("port", sa.INTEGER(), nullable=True),
            sa.Column("user", sa.Text(), nullable=True),
            sa.Column("password_ciphertext", sa.LargeBinary(), nullable=True),
            sa.Column("from_addr", sa.Text(), nullable=True),
            sa.Column(
                "use_tls",
                sa.Boolean(),
                server_default=sa.text("1"),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.Text(),
                server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ','now'))"),
                nullable=False,
            ),
        )


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    if _has_table("email_settings"):
        op.drop_table("email_settings")
    if _has_index("password_reset_otps", "idx_password_reset_otps_user"):
        op.drop_index(
            "idx_password_reset_otps_user", table_name="password_reset_otps"
        )
    if _has_table("password_reset_otps"):
        op.drop_table("password_reset_otps")
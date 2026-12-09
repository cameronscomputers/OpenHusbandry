"""Shareable HA sensors

Extends the resource_shares CHECK constraint to allow
``resource_type = 'ha_sensor'`` (rows reference ``ha_entity_mappings.id``),
so individual Home Assistant entity mappings can be shared with other
keepers like enclosures, reptiles and feeders.

SQLite cannot ALTER a CHECK constraint, so resource_shares is rebuilt
(create-new / copy / drop / rename). No rows are lost.

Revision ID: 0014_share_ha_sensor
Revises: 0013_reptile_owner_name_unique
Create Date: 2026-12-09

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0014_share_ha_sensor"
down_revision: Union[str, None] = "0013_reptile_owner_name_unique"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _rebuild(check_types: str) -> None:
    op.execute("PRAGMA foreign_keys=OFF")
    op.execute(
        f"""
        CREATE TABLE "resource_shares_new" (
            id INTEGER NOT NULL,
            resource_type TEXT NOT NULL,
            resource_id INTEGER NOT NULL,
            shared_with_user_id INTEGER NOT NULL,
            permission TEXT NOT NULL DEFAULT 'view',
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            PRIMARY KEY (id),
            FOREIGN KEY (shared_with_user_id) REFERENCES users (id) ON DELETE CASCADE,
            CHECK (resource_type IN ({check_types})),
            CHECK (permission IN ('view','edit')),
            UNIQUE (resource_type, resource_id, shared_with_user_id)
        )
        """
    )
    op.execute(
        "INSERT INTO resource_shares_new "
        "(id, resource_type, resource_id, shared_with_user_id, permission, created_at) "
        "SELECT id, resource_type, resource_id, shared_with_user_id, permission, created_at "
        f"FROM resource_shares WHERE resource_type IN ({check_types})"
    )
    op.execute("DROP TABLE resource_shares")
    op.execute("ALTER TABLE resource_shares_new RENAME TO resource_shares")
    op.execute("PRAGMA foreign_keys=ON")


def upgrade() -> None:
    _rebuild("'enclosure','reptile','feeder','ha_sensor'")
    op.execute(
        "CREATE INDEX idx_resource_shares_user ON resource_shares (shared_with_user_id)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX idx_resource_shares_user")
    _rebuild("'enclosure','reptile','feeder'")
    op.execute(
        "CREATE INDEX idx_resource_shares_user ON resource_shares (shared_with_user_id)"
    )
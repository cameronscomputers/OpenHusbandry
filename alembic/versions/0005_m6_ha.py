"""M6 — Home Assistant: out-of-range alert kind, mapping thresholds, ha_cache

Extends the alerts.kind check set with 'sensor_out_of_range' (poller-raised
alerts for mapped sensors reading outside their min/max range) and the
ha_entity_mappings.kind check set with 'thermostat'. SQLite cannot ALTER a
CHECK in place, so both tables are rebuilt and their data copied (same
staging pattern as 0002–0004). ha_entity_mappings also gains nullable
min_value/max_value threshold columns in the same pass.

ha_cache stores the latest cached reading per mapped entity (the poller's
output) so page loads never call HA directly.

Revision ID: 0005_m6_ha
Revises: 0004_water_change
Create Date: 2026-12-02

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0005_m6_ha"
down_revision: Union[str, None] = "0004_water_change"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UTC_NOW = sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ','now'))")

ALERT_KINDS_CHECK = (
    "kind IN ('low_stock','missed_feeding','missed_task','ha_offline',"
    "'sensor_out_of_range')"
)
PREV_ALERT_KINDS_CHECK = "kind IN ('low_stock','missed_feeding','missed_task','ha_offline')"

MAPPING_KINDS_CHECK = "kind IN ('temperature','humidity','thermostat')"
PREV_MAPPING_KINDS_CHECK = "kind IN ('temperature','humidity')"


def _rebuild_tables(alert_check: str, mapping_check: str) -> None:
    """Recreate alerts and ha_entity_mappings with the new CHECKs (and the
    new threshold columns), preserving ids and data."""
    op.execute(
        f"""
        CREATE TABLE alerts_m6 (
            id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            reference_type TEXT,
            reference_id INTEGER,
            message TEXT NOT NULL,
            dedupe_key TEXT,
            created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')) NOT NULL,
            resolved_at TEXT,
            PRIMARY KEY (id),
            UNIQUE (dedupe_key),
            CHECK ({alert_check})
        )
        """
    )
    op.execute(
        f"""
        CREATE TABLE ha_entity_mappings_m6 (
            id INTEGER NOT NULL,
            entity_id TEXT NOT NULL,
            enclosure_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            unit TEXT,
            min_value FLOAT,
            max_value FLOAT,
            is_active BOOLEAN NOT NULL DEFAULT 1,
            created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')) NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (entity_id),
            CHECK ({mapping_check}),
            FOREIGN KEY (enclosure_id) REFERENCES enclosures (id) ON DELETE CASCADE
        )
        """
    )

    op.execute(
        "INSERT INTO alerts_m6 (id, kind, reference_type, reference_id, message,"
        " dedupe_key, created_at, resolved_at)"
        " SELECT id, kind, reference_type, reference_id, message, dedupe_key,"
        " created_at, resolved_at FROM alerts"
    )
    op.execute(
        "INSERT INTO ha_entity_mappings_m6 (id, entity_id, enclosure_id, kind, unit,"
        " is_active, created_at)"
        " SELECT id, entity_id, enclosure_id, kind, unit, is_active, created_at"
        " FROM ha_entity_mappings"
    )

    op.execute("DROP TABLE alerts")
    op.execute("DROP TABLE ha_entity_mappings")

    op.execute("ALTER TABLE alerts_m6 RENAME TO alerts")
    op.execute("ALTER TABLE ha_entity_mappings_m6 RENAME TO ha_entity_mappings")

    # Indexes do not survive a table rebuild.
    op.execute(
        "CREATE INDEX idx_alerts_open ON alerts (created_at DESC)"
        " WHERE resolved_at IS NULL"
    )


def upgrade() -> None:
    _rebuild_tables(ALERT_KINDS_CHECK, MAPPING_KINDS_CHECK)
    op.create_table(
        "ha_cache",
        sa.Column("entity_id", sa.Text(), primary_key=True),
        sa.Column("value", sa.Float(), nullable=True),
        sa.Column("unit", sa.Text(), nullable=True),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), server_default=UTC_NOW, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("ha_cache")
    _rebuild_tables(PREV_ALERT_KINDS_CHECK, PREV_MAPPING_KINDS_CHECK)

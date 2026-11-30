"""initial schema (mirrors schema.sql)

Revision ID: 0001_initial
Revises:
Create Date: 2026-11-29

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0001_initial"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UTC_NOW = sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ','now'))")
UTC_DATE_NOW = sa.text("(strftime('%Y-%m-%dT%H:%M:%F','now'))")


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.INTEGER(), primary_key=True),
        sa.Column("email", sa.Text(collation="NOCASE"), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), server_default=sa.text("'keeper'"), nullable=False),
        sa.Column("created_at", sa.Text(), server_default=UTC_NOW, nullable=False),
        sa.Column("last_login_at", sa.Text(), nullable=True),
        sa.UniqueConstraint("email"),
        sa.CheckConstraint("role IN ('admin','keeper','viewer')"),
    )

    op.create_table(
        "enclosures",
        sa.Column("id", sa.INTEGER(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("location", sa.Text(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), server_default=UTC_NOW, nullable=False),
        sa.UniqueConstraint("name"),
    )

    op.create_table(
        "reptiles",
        sa.Column("id", sa.INTEGER(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("species", sa.Text(), nullable=False),
        sa.Column("morph", sa.Text(), nullable=True),
        sa.Column("sex", sa.Text(), nullable=True),
        sa.Column("hatch_date", sa.Text(), nullable=True),
        sa.Column("acquired_date", sa.Text(), nullable=True),
        sa.Column(
            "enclosure_id", sa.INTEGER(),
            sa.ForeignKey("enclosures.id", ondelete="SET NULL"), nullable=True,
        ),
        sa.Column("photo_path", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), server_default=sa.text("'active'"), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        # schema.sql uses %F (date only) here — preserved verbatim
        sa.Column("created_at", sa.Text(), server_default=UTC_DATE_NOW, nullable=False),
        sa.UniqueConstraint("name"),
        sa.CheckConstraint("sex IN ('male','female','unknown')"),
        sa.CheckConstraint("status IN ('active','deceased')"),
    )
    op.create_index(
        "idx_reptiles_enclosure", "reptiles", ["enclosure_id"],
        unique=False, sqlite_where=sa.text("status = 'active'"),
    )

    op.create_table(
        "feeder_items",
        sa.Column("id", sa.INTEGER(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("category", sa.Text(), server_default=sa.text("'other'"), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_at", sa.Text(), server_default=UTC_NOW, nullable=False),
        sa.UniqueConstraint("name"),
        sa.CheckConstraint("category IN ('rodent','roach','insect','worm','other')"),
    )

    op.create_table(
        "feeder_sizes",
        sa.Column("id", sa.INTEGER(), primary_key=True),
        sa.Column("feeder_item_id", sa.INTEGER(),
                  sa.ForeignKey("feeder_items.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("sort_order", sa.INTEGER(), server_default=sa.text("0"), nullable=False),
        sa.UniqueConstraint("feeder_item_id", "name"),
    )

    op.create_table(
        "feeder_stock",
        sa.Column("id", sa.INTEGER(), primary_key=True),
        sa.Column("feeder_size_id", sa.INTEGER(),
                  sa.ForeignKey("feeder_sizes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("quantity", sa.INTEGER(), server_default=sa.text("0"), nullable=False),
        sa.Column("low_stock_at", sa.INTEGER(), server_default=sa.text("5"), nullable=False),
        sa.Column("updated_at", sa.Text(), server_default=UTC_NOW, nullable=False),
        sa.UniqueConstraint("feeder_size_id"),
        sa.CheckConstraint("quantity >= 0"),
    )

    op.create_table(
        "feedings",
        sa.Column("id", sa.INTEGER(), primary_key=True),
        sa.Column("reptile_id", sa.INTEGER(),
                  sa.ForeignKey("reptiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("feeder_size_id", sa.INTEGER(),
                  sa.ForeignKey("feeder_sizes.id", ondelete="SET NULL"), nullable=True),
        sa.Column("count", sa.INTEGER(), server_default=sa.text("1"), nullable=False),
        sa.Column("accepted", sa.Text(), server_default=sa.text("'accepted'"), nullable=False),
        sa.Column("feed_type", sa.Text(), nullable=True),
        sa.Column("assisted", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("user_id", sa.INTEGER(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("fed_at", sa.Text(), server_default=UTC_NOW, nullable=False),
        sa.CheckConstraint("count > 0"),
        sa.CheckConstraint("accepted IN ('accepted','refused')"),
        sa.CheckConstraint("feed_type IN ('frozen_thawed','live','other')"),
    )
    op.create_index(
        "idx_feedings_reptile_time", "feedings",
        ["reptile_id", sa.column("fed_at").desc()],
        unique=False,
    )
    op.create_index(
        "idx_feedings_time", "feedings", [sa.column("fed_at").desc()],
        unique=False,
    )

    op.create_table(
        "stock_movements",
        sa.Column("id", sa.INTEGER(), primary_key=True),
        sa.Column("feeder_size_id", sa.INTEGER(),
                  sa.ForeignKey("feeder_sizes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("delta", sa.INTEGER(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        # circular FK: added after feedings exist (mirrors schema.sql)
        sa.Column("feeding_id", sa.INTEGER(),
                  sa.ForeignKey("feedings.id", ondelete="SET NULL"), nullable=True),
        sa.Column("user_id", sa.INTEGER(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), server_default=UTC_NOW, nullable=False),
        sa.CheckConstraint("reason IN ('restock','feeding','waste','correction')"),
    )
    op.create_index(
        "idx_stock_movements_size_time", "stock_movements",
        ["feeder_size_id", sa.column("created_at").desc()],
        unique=False,
    )

    op.create_table(
        "weights",
        sa.Column("id", sa.INTEGER(), primary_key=True),
        sa.Column("reptile_id", sa.INTEGER(),
                  sa.ForeignKey("reptiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("grams", sa.Float(), nullable=False),
        sa.Column("weighed_at", sa.Text(), server_default=UTC_NOW, nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("user_id", sa.INTEGER(), sa.ForeignKey("users.id"), nullable=True),
        sa.UniqueConstraint("reptile_id", "weighed_at"),
        sa.CheckConstraint("grams > 0"),
    )
    op.create_index(
        "idx_weights_reptile_time", "weights",
        ["reptile_id", sa.column("weighed_at").desc()],
        unique=False,
    )

    op.create_table(
        "events",
        sa.Column("id", sa.INTEGER(), primary_key=True),
        sa.Column("reptile_id", sa.INTEGER(),
                  sa.ForeignKey("reptiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("occurred_at", sa.Text(), server_default=UTC_NOW, nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("user_id", sa.INTEGER(), sa.ForeignKey("users.id"), nullable=True),
        sa.CheckConstraint(
            "event_type IN ('shed_pre','shed_complete','shed_incomplete',"
            "'substrate_change','fecal','vet','health_note')"
        ),
    )
    op.create_index(
        "idx_events_reptile_time", "events",
        ["reptile_id", sa.column("occurred_at").desc()],
        unique=False,
    )

    op.create_table(
        "sheds",
        sa.Column("id", sa.INTEGER(), primary_key=True),
        sa.Column("event_id", sa.INTEGER(),
                  sa.ForeignKey("events.id", ondelete="CASCADE"), nullable=False),
        sa.Column("quality", sa.Text(), server_default=sa.text("'complete'"), nullable=False),
        sa.Column("duration_days", sa.INTEGER(), nullable=True),
        sa.Column("difficulty", sa.Text(), nullable=True),
        sa.UniqueConstraint("event_id"),
        sa.CheckConstraint("quality IN ('complete','incomplete')"),
        sa.CheckConstraint("difficulty IN ('easy','moderate','hard')"),
    )

    op.create_table(
        "schedules",
        sa.Column("id", sa.INTEGER(), primary_key=True),
        sa.Column("target_type", sa.Text(), nullable=False),
        sa.Column("target_id", sa.INTEGER(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("period", sa.INTEGER(), nullable=False),
        sa.Column("unit", sa.Text(), nullable=False),
        sa.Column("anchor_date", sa.Text(), nullable=False),
        sa.Column("next_due_at", sa.Text(), nullable=False),
        sa.Column("feeder_size_id", sa.INTEGER(),
                  sa.ForeignKey("feeder_sizes.id", ondelete="SET NULL"), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_at", sa.Text(), server_default=UTC_NOW, nullable=False),
        sa.CheckConstraint("target_type IN ('reptile','enclosure')"),
        sa.CheckConstraint("kind IN ('feeding','substrate','health_check','other')"),
        sa.CheckConstraint("unit IN ('day','week','month')"),
    )
    op.create_index(
        "idx_schedules_due", "schedules", ["next_due_at"],
        unique=False, sqlite_where=sa.text("is_active = 1"),
    )

    op.create_table(
        "schedule_runs",
        sa.Column("id", sa.INTEGER(), primary_key=True),
        sa.Column("schedule_id", sa.INTEGER(),
                  sa.ForeignKey("schedules.id", ondelete="CASCADE"), nullable=False),
        sa.Column("due_date", sa.Text(), nullable=False),
        sa.Column("feeding_id", sa.INTEGER(),
                  sa.ForeignKey("feedings.id", ondelete="SET NULL"), nullable=True),
        sa.Column("event_id", sa.INTEGER(),
                  sa.ForeignKey("events.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.Text(), server_default=UTC_NOW, nullable=False),
        sa.UniqueConstraint("schedule_id", "due_date"),
    )

    op.create_table(
        "ha_settings",
        sa.Column("id", sa.INTEGER(), primary_key=True),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("token_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("poll_interval_seconds", sa.INTEGER(), server_default=sa.text("120"), nullable=False),
        sa.Column("notify_service", sa.Text(), nullable=True),
        sa.Column("last_sync_at", sa.Text(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.Text(), server_default=UTC_NOW, nullable=False),
        sa.CheckConstraint("id = 1"),
    )

    op.create_table(
        "ha_entity_mappings",
        sa.Column("id", sa.INTEGER(), primary_key=True),
        sa.Column("entity_id", sa.Text(), nullable=False),
        sa.Column("enclosure_id", sa.INTEGER(),
                  sa.ForeignKey("enclosures.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("unit", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_at", sa.Text(), server_default=UTC_NOW, nullable=False),
        sa.UniqueConstraint("entity_id"),
        sa.CheckConstraint("kind IN ('temperature','humidity')"),
    )

    op.create_table(
        "alerts",
        sa.Column("id", sa.INTEGER(), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("reference_type", sa.Text(), nullable=True),
        sa.Column("reference_id", sa.INTEGER(), nullable=True),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("dedupe_key", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), server_default=UTC_NOW, nullable=False),
        sa.Column("resolved_at", sa.Text(), nullable=True),
        sa.UniqueConstraint("dedupe_key"),
        sa.CheckConstraint("kind IN ('low_stock','missed_feeding','missed_task','ha_offline')"),
    )
    op.create_index(
        "idx_alerts_open", "alerts", [sa.column("created_at").desc()],
        unique=False, sqlite_where=sa.text("resolved_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("idx_alerts_open", table_name="alerts")
    op.drop_table("alerts")
    op.drop_table("ha_entity_mappings")
    op.drop_table("ha_settings")
    op.drop_table("schedule_runs")
    op.drop_index("idx_schedules_due", table_name="schedules")
    op.drop_table("schedules")
    op.drop_table("sheds")
    op.drop_index("idx_events_reptile_time", table_name="events")
    op.drop_table("events")
    op.drop_index("idx_weights_reptile_time", table_name="weights")
    op.drop_table("weights")
    op.drop_index("idx_stock_movements_size_time", table_name="stock_movements")
    op.drop_table("stock_movements")
    op.drop_index("idx_feedings_time", table_name="feedings")
    op.drop_index("idx_feedings_reptile_time", table_name="feedings")
    op.drop_table("feedings")
    op.drop_table("feeder_stock")
    op.drop_table("feeder_sizes")
    op.drop_table("feeder_items")
    op.drop_index("idx_reptiles_enclosure", table_name="reptiles")
    op.drop_table("reptiles")
    op.drop_table("enclosures")
    op.drop_table("users")

"""SQLAlchemy models mirroring schema.sql (the reference design).

All timestamps are stored as UTC text in ``YYYY-MM-DDTHH:MM:SS.mmmZ`` format,
matching the schema.sql ``strftime`` server defaults exactly.
"""
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Float,
    column,
    ForeignKey,
    Index,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.sqlite import INTEGER
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base

UTC_NOW = text("(strftime('%Y-%m-%dT%H:%M:%fZ','now'))")
UTC_DATE_NOW = text("(strftime('%Y-%m-%dT%H:%M:%F','now'))")


def utcnow() -> str:
    """Python-side default matching the schema.sql server default format.

    Note: in Python ``%f`` is 6-digit microseconds (no dot), while in SQLite
    it means ``SS.SSS``. Truncate to milliseconds to keep the two identical.
    """
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    email: Mapped[str] = mapped_column(Text(collation="NOCASE"), unique=True)
    password_hash: Mapped[str] = mapped_column(Text)
    display_name: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text, default="keeper", server_default=text("'keeper'"))
    created_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )
    last_login_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    # This keeper's own Home Assistant notify service (e.g.
    # "notify.mobile_app_..."). NULL = fall back to the global
    # HASettings.notify_service for scheduler alert fan-out.
    ha_notify_service: Mapped[str | None] = mapped_column(Text, nullable=True)
    # UI theme preference: 'light', 'dark', or 'system' (follow the OS
    # prefers-color-scheme). Validated app-side; no DB CHECK constraint
    # because SQLite can't add one without a table rebuild.
    theme: Mapped[str] = mapped_column(
        Text, default="system", server_default=text("'system'")
    )

    __table_args__ = (
        CheckConstraint("role IN ('admin','keeper','viewer')"),
    )

    feedings: Mapped[list["Feeding"]] = relationship(back_populates="user")
    weights: Mapped[list["Weight"]] = relationship(back_populates="user")
    events: Mapped[list["Event"]] = relationship(back_populates="user")
    stock_movements: Mapped[list["StockMovement"]] = relationship(back_populates="user")
    shopping_list_items: Mapped[list["ShoppingListItem"]] = relationship(
        back_populates="owner", cascade="all, delete-orphan"
    )
    shopping_qty_overrides: Mapped[list["ShoppingQtyOverride"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    notification_prefs: Mapped[list["UserNotificationPref"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class Enclosure(Base):
    __tablename__ = "enclosures"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    name: Mapped[str] = mapped_column(Text, unique=True)
    location: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )

    owner: Mapped["User | None"] = relationship()
    reptiles: Mapped[list["Reptile"]] = relationship(back_populates="enclosure")
    ha_mappings: Mapped[list["HAEntityMapping"]] = relationship(
        back_populates="enclosure", cascade="all, delete-orphan"
    )
    lamps: Mapped[list["EnclosureLamp"]] = relationship(
        back_populates="enclosure", cascade="all, delete-orphan"
    )
    bulb_changes: Mapped[list["BulbChange"]] = relationship(
        back_populates="enclosure", cascade="all, delete-orphan"
    )


class Reptile(Base):
    __tablename__ = "reptiles"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    species: Mapped[str] = mapped_column(Text)
    morph: Mapped[str | None] = mapped_column(Text, nullable=True)
    sex: Mapped[str | None] = mapped_column(Text, nullable=True)
    hatch_date: Mapped[str | None] = mapped_column(Text, nullable=True)
    acquired_date: Mapped[str | None] = mapped_column(Text, nullable=True)
    enclosure_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("enclosures.id", ondelete="SET NULL"), nullable=True
    )
    # Free-text where the animal lives (room, shelf, garage…). Independent of
    # the enclosure's own location: useful for unhoused reptiles too.
    location: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    photo_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        Text, default="active", server_default=text("'active'")
    )
    status_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    status_date: Mapped[str | None] = mapped_column(Text, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Default feeder prefilled on the feeding form (and bulk quick-log):
    # which feeder size to offer, and how many. NULL = no default.
    default_feeder_size_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("feeder_sizes.id", ondelete="SET NULL"), nullable=True
    )
    default_feeder_qty: Mapped[int | None] = mapped_column(INTEGER, nullable=True)
    # NOTE: schema.sql intentionally uses %F (date only) here — preserved verbatim.
    created_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_DATE_NOW, insert_default=UTC_DATE_NOW
    )

    __table_args__ = (
        # Per-owner uniqueness: two keepers may both have a "Ziggy", but a
        # single keeper cannot. SQLite treats NULL owner_id rows as distinct
        # in a UNIQUE constraint, so ownerless reptiles may share names.
        UniqueConstraint("owner_id", "name", name="uq_reptiles_owner_name"),
        CheckConstraint("sex IN ('male','female','unknown')"),
        CheckConstraint("status IN ('active','sold','deceased')"),
        Index("idx_reptiles_enclosure", "enclosure_id", sqlite_where=text("status = 'active'")),
    )

    owner: Mapped["User | None"] = relationship()
    enclosure: Mapped["Enclosure | None"] = relationship(back_populates="reptiles")
    feedings: Mapped[list["Feeding"]] = relationship(
        back_populates="reptile", cascade="all, delete-orphan"
    )
    weights: Mapped[list["Weight"]] = relationship(
        back_populates="reptile", cascade="all, delete-orphan"
    )
    events: Mapped[list["Event"]] = relationship(
        back_populates="reptile", cascade="all, delete-orphan"
    )
    # Convenience for displaying the prefilled feeder on the detail page;
    # ownership/visibility of the feeder itself is unaffected.
    default_feeder_size: Mapped["FeederSize | None"] = relationship(
        foreign_keys=[default_feeder_size_id]
    )


class FeederItem(Base):
    __tablename__ = "feeder_items"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    name: Mapped[str] = mapped_column(Text, unique=True)
    category: Mapped[str] = mapped_column(
        Text, default="other", server_default=text("'other'")
    )
    owner_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    storage_location: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("1")
    )
    is_archived: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("0"), nullable=False
    )
    track_inventory: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("1"), nullable=False
    )
    # Buy-as-needed: when off, the item keeps its sizes and on-hand display,
    # but has no low-stock threshold/reorder quantity — no automatic cart
    # suggestions and no low-stock alerts. Bulb-cycle due dates still add it
    # to the cart (the bulb schedule knows what's needed).
    restock: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("1"), nullable=False
    )
    created_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )

    owner: Mapped["User | None"] = relationship()
    sizes: Mapped[list["FeederSize"]] = relationship(
        back_populates="item", cascade="all, delete-orphan"
    )


class FeederSize(Base):
    __tablename__ = "feeder_sizes"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    feeder_item_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("feeder_items.id", ondelete="CASCADE")
    )
    name: Mapped[str] = mapped_column(Text)
    sort_order: Mapped[int] = mapped_column(INTEGER, default=0, server_default=text("0"))
    supplier: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_restocked_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Per-size buy-as-needed flag: when off, this size has no low-stock
    # alerts and no shopping-list suggestions (the item's other sizes are
    # unaffected). Moved down from the item level — each size can be tracked
    # differently.
    restock: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("1"), nullable=False
    )
    is_archived: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("0"), nullable=False
    )
    # Pricing (all optional, dollars). Two ways to record a price: as a pack
    # ("$25.00 per 500") or as a bare per-unit cost. The per-unit price shown
    # around the app is derived, never stored twice — see ``unit_price``.
    pack_size: Mapped[int | None] = mapped_column(INTEGER, nullable=True)
    pack_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    unit_cost: Mapped[float | None] = mapped_column(Float, nullable=True)

    __table_args__ = (UniqueConstraint("feeder_item_id", "name"),)

    @property
    def unit_price(self) -> float | None:
        """Best-known per-unit price in dollars, or None when unpriced.

        A pack price wins when both parts are present (``pack_cost`` with
        ``pack_size > 0``); otherwise a directly-entered ``unit_cost`` is
        used. Display code rounds; storage keeps full precision.
        """
        if self.pack_cost is not None and self.pack_size and self.pack_size > 0:
            return self.pack_cost / self.pack_size
        return self.unit_cost

    item: Mapped["FeederItem"] = relationship(back_populates="sizes")
    stock: Mapped["FeederStock | None"] = relationship(
        back_populates="size", uselist=False, cascade="all, delete-orphan"
    )
    movements: Mapped[list["StockMovement"]] = relationship(
        back_populates="size", cascade="all, delete-orphan"
    )
    feedings: Mapped[list["Feeding"]] = relationship(back_populates="feeder_size")
    schedules: Mapped[list["Schedule"]] = relationship(back_populates="feeder_size")
    shopping_items: Mapped[list["ShoppingListItem"]] = relationship(
        back_populates="feeder_size"
    )
    qty_overrides: Mapped[list["ShoppingQtyOverride"]] = relationship(
        back_populates="feeder_size", cascade="all, delete-orphan"
    )


class FeederStock(Base):
    __tablename__ = "feeder_stock"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    feeder_size_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("feeder_sizes.id", ondelete="CASCADE"), unique=True
    )
    quantity: Mapped[int] = mapped_column(INTEGER, default=0, server_default=text("0"))
    low_stock_at: Mapped[int] = mapped_column(INTEGER, default=5, server_default=text("5"))
    max_stock: Mapped[int | None] = mapped_column(INTEGER, nullable=True)
    updated_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )

    __table_args__ = (CheckConstraint("quantity >= 0"),)

    size: Mapped["FeederSize"] = relationship(back_populates="stock")


class Feeding(Base):
    __tablename__ = "feedings"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    reptile_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("reptiles.id", ondelete="CASCADE")
    )
    feeder_size_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("feeder_sizes.id", ondelete="SET NULL"), nullable=True
    )
    count: Mapped[int] = mapped_column(INTEGER, default=1, server_default=text("1"))
    accepted: Mapped[str] = mapped_column(
        Text, default="accepted", server_default=text("'accepted'")
    )
    feed_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    assisted: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("users.id"), nullable=True
    )
    fed_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )

    __table_args__ = (
        CheckConstraint("count > 0"),
        CheckConstraint("accepted IN ('accepted','refused','regurgitated')"),
        CheckConstraint("feed_type IN ('frozen_thawed','live','other')"),
        Index("idx_feedings_reptile_time", column("reptile_id"), column("fed_at").desc()),
        Index("idx_feedings_time", column("fed_at").desc()),
    )

    reptile: Mapped["Reptile"] = relationship(back_populates="feedings")
    feeder_size: Mapped["FeederSize | None"] = relationship(back_populates="feedings")
    user: Mapped["User | None"] = relationship(back_populates="feedings")
    stock_movement: Mapped["StockMovement | None"] = relationship(
        back_populates="feeding", uselist=False
    )
    schedule_runs: Mapped[list["ScheduleRun"]] = relationship(back_populates="feeding")


class StockMovement(Base):
    __tablename__ = "stock_movements"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    feeder_size_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("feeder_sizes.id", ondelete="CASCADE")
    )
    delta: Mapped[int] = mapped_column(INTEGER)
    reason: Mapped[str] = mapped_column(Text)
    feeding_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("feedings.id", ondelete="SET NULL"), nullable=True
    )
    user_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("users.id"), nullable=True
    )
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )

    __table_args__ = (
        CheckConstraint(
            "reason IN ('restock','feeding','waste','correction','replacement')"
        ),
        Index(
            "idx_stock_movements_size_time",
            column("feeder_size_id"),
            column("created_at").desc(),
        ),
    )

    size: Mapped["FeederSize"] = relationship(back_populates="movements")
    feeding: Mapped["Feeding | None"] = relationship(back_populates="stock_movement")
    user: Mapped["User | None"] = relationship(back_populates="stock_movements")


class Weight(Base):
    __tablename__ = "weights"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    reptile_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("reptiles.id", ondelete="CASCADE")
    )
    grams: Mapped[float] = mapped_column(Float)
    weighed_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("users.id"), nullable=True
    )

    __table_args__ = (
        CheckConstraint("grams > 0"),
        UniqueConstraint("reptile_id", "weighed_at"),
        Index("idx_weights_reptile_time", column("reptile_id"), column("weighed_at").desc()),
    )

    reptile: Mapped["Reptile"] = relationship(back_populates="weights")
    user: Mapped["User | None"] = relationship(back_populates="weights")


class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    reptile_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("reptiles.id", ondelete="CASCADE")
    )
    event_type: Mapped[str] = mapped_column(Text)
    occurred_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("users.id"), nullable=True
    )

    __table_args__ = (
        CheckConstraint(
            "event_type IN ('shed_pre','shed_complete','shed_incomplete',"
            "'substrate_change','fecal','vet','health_note','medication',"
            "'cleaning','handling','water_change','transfer')"
        ),
        Index("idx_events_reptile_time", column("reptile_id"), column("occurred_at").desc()),
    )

    reptile: Mapped["Reptile"] = relationship(back_populates="events")
    user: Mapped["User | None"] = relationship(back_populates="events")
    shed: Mapped["Shed | None"] = relationship(
        back_populates="event", uselist=False, cascade="all, delete-orphan"
    )
    schedule_runs: Mapped[list["ScheduleRun"]] = relationship(back_populates="event")


class Shed(Base):
    __tablename__ = "sheds"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    event_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("events.id", ondelete="CASCADE"), unique=True
    )
    quality: Mapped[str] = mapped_column(
        Text, default="complete", server_default=text("'complete'")
    )
    duration_days: Mapped[int | None] = mapped_column(INTEGER, nullable=True)
    difficulty: Mapped[str | None] = mapped_column(Text, nullable=True)
    assisted: Mapped[bool] = mapped_column(Boolean, server_default=text("0"))

    __table_args__ = (
        CheckConstraint("quality IN ('complete','incomplete')"),
        CheckConstraint("difficulty IN ('easy','moderate','hard')"),
    )

    event: Mapped["Event"] = relationship(back_populates="shed")


class Schedule(Base):
    __tablename__ = "schedules"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    target_type: Mapped[str] = mapped_column(Text)
    target_id: Mapped[int] = mapped_column(INTEGER)
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    period: Mapped[int] = mapped_column(INTEGER)
    unit: Mapped[str] = mapped_column(Text)
    anchor_date: Mapped[str] = mapped_column(Text)
    next_due_at: Mapped[str] = mapped_column(Text)
    feeder_size_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("feeder_sizes.id", ondelete="SET NULL"), nullable=True
    )
    # Default prey count for the quick-log feeding form; NULL falls back to
    # the existing behavior (last logged quantity, or 1).
    default_feeder_qty: Mapped[int | None] = mapped_column(INTEGER, nullable=True)
    # Comma-separated ISO weekday numbers (0=Mon..6=Sun) the cycle may land
    # on; NULL/empty means every day. Due dates roll forward to the next
    # allowed weekday instead of falling on a weekend.
    days_of_week: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("1"))
    created_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )

    __table_args__ = (
        CheckConstraint("target_type IN ('reptile','enclosure')"),
        CheckConstraint(
            "kind IN ('feeding','cleaning','supplement','weighing','custom','water_change',"
            "'bulb_replacement')"
        ),
        CheckConstraint("unit IN ('day','week','month')"),
        Index(
            "idx_schedules_due",
            "next_due_at",
            sqlite_where=text("is_active = 1"),
        ),
    )

    feeder_size: Mapped["FeederSize | None"] = relationship(back_populates="schedules")
    runs: Mapped[list["ScheduleRun"]] = relationship(
        back_populates="schedule", cascade="all, delete-orphan"
    )


class ScheduleRun(Base):
    __tablename__ = "schedule_runs"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    schedule_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("schedules.id", ondelete="CASCADE")
    )
    due_date: Mapped[str] = mapped_column(Text)
    feeding_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("feedings.id", ondelete="SET NULL"), nullable=True
    )
    event_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("events.id", ondelete="SET NULL"), nullable=True
    )
    # A skipped cycle still closes the due date (and resolves the overdue
    # alert) but writes no Feeding/Event record — ``note`` may explain why.
    skipped: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )

    __table_args__ = (UniqueConstraint("schedule_id", "due_date"),)

    schedule: Mapped["Schedule"] = relationship(back_populates="runs")
    feeding: Mapped["Feeding | None"] = relationship(back_populates="schedule_runs")
    event: Mapped["Event | None"] = relationship(back_populates="schedule_runs")


class EnclosureLamp(Base):
    """A lamp in an enclosure, optionally linked to the bulb size it takes.

    Configuration only — the schedule-driven replacement tracking lives on
    the ``bulb_replacement`` schedule. Used to prefill the quick-actions
    bulb-change card (enclosure → lamp → bulb size)."""

    __tablename__ = "enclosure_lamps"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    enclosure_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("enclosures.id", ondelete="CASCADE")
    )
    name: Mapped[str] = mapped_column(Text)
    bulb_size_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("feeder_sizes.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )

    __table_args__ = (UniqueConstraint("enclosure_id", "name"),)

    enclosure: Mapped["Enclosure"] = relationship(back_populates="lamps")
    bulb_size: Mapped["FeederSize | None"] = relationship()


class BulbChange(Base):
    """A logged bulb change (manual, from the enclosure page or quick
    actions). ``occurred_at`` is a full UTC instant — the selected local
    date stored as local midnight — so it sorts chronologically in the
    recent-activity feed. Stock deduction happens at insert time."""

    __tablename__ = "bulb_changes"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    enclosure_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("enclosures.id", ondelete="CASCADE")
    )
    bulb_size_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("feeder_sizes.id", ondelete="SET NULL"), nullable=True
    )
    # How many bulbs were replaced (default 1). Used for the stock deduction
    # at insert time — qty bulbs come off the size's on-hand stock.
    quantity: Mapped[int] = mapped_column(
        INTEGER, default=1, server_default=text("1"), nullable=False
    )
    occurred_at: Mapped[str] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )

    enclosure: Mapped["Enclosure"] = relationship(back_populates="bulb_changes")
    bulb_size: Mapped["FeederSize | None"] = relationship()
    user: Mapped["User | None"] = relationship()

    __table_args__ = (
        Index(
            "idx_bulb_changes_enclosure",
            "enclosure_id",
            column("occurred_at").desc(),
        ),
    )


class HASettings(Base):
    __tablename__ = "ha_settings"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    base_url: Mapped[str] = mapped_column(Text)
    token_ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    poll_interval_seconds: Mapped[int] = mapped_column(
        INTEGER, default=120, server_default=text("120")
    )
    notify_service: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_sync_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )

    __table_args__ = (CheckConstraint("id = 1"),)


class HAEntityMapping(Base):
    __tablename__ = "ha_entity_mappings"

    # ResourceShare rows use this type (the tablename fallback would give
    # "ha_entity_mapping"). Mappings have no owner_id of their own — access
    # flows through the parent enclosure's owner and shares.
    SHARE_RESOURCE_TYPE = "ha_sensor"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    entity_id: Mapped[str] = mapped_column(Text, unique=True)
    enclosure_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("enclosures.id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(Text)
    unit: Mapped[str | None] = mapped_column(Text, nullable=True)
    display_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    min_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("1"))
    created_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )

    __table_args__ = (
        CheckConstraint("kind IN ('temperature','humidity','thermostat')"),
    )

    enclosure: Mapped["Enclosure"] = relationship(back_populates="ha_mappings")


class HACache(Base):
    """Latest cached reading per HA entity (the poller's output).

    Page loads read this table only — never HA directly.
    """

    __tablename__ = "ha_cache"

    entity_id: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    unit: Mapped[str | None] = mapped_column(Text, nullable=True)
    state: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )


class Alert(Base):
    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    kind: Mapped[str] = mapped_column(Text)
    reference_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    reference_id: Mapped[int | None] = mapped_column(INTEGER, nullable=True)
    message: Mapped[str] = mapped_column(Text)
    dedupe_key: Mapped[str | None] = mapped_column(Text, unique=True, nullable=True)
    created_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )
    resolved_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Alert-level mute: the alert stays open on the dashboard but the
    # scheduler skips its HA push fan-out. Room-wide alerts (low stock) have
    # no per-resource mute, so this is the only way to quiet one.
    silenced: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))

    __table_args__ = (
        CheckConstraint(
            "kind IN ('low_stock','missed_feeding','missed_task','ha_offline',"
            "'sensor_out_of_range')"
        ),
        Index(
            "idx_alerts_open",
            column("created_at").desc(),
            sqlite_where=text("resolved_at IS NULL"),
        ),
    )


class HAHistory(Base):
    """Short cached window of HA sensor history (sparkline data, M6).

    One row per numeric state, written by the background history job over a
    14-day window. Page loads read this table only — never HA directly. The
    full history stays in Home Assistant.
    """

    __tablename__ = "ha_history"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    entity_id: Mapped[str] = mapped_column(Text)
    started_at: Mapped[str] = mapped_column(Text)
    value: Mapped[float] = mapped_column(Float)

    __table_args__ = (
        UniqueConstraint("entity_id", "started_at"),
        Index("idx_ha_history_entity_started", "entity_id", "started_at"),
    )


class ResourceShare(Base):
    """Grants a user access to a resource they don't own.

    ``resource_type`` is one of ``enclosure`` / ``reptile`` / ``feeder`` /
    ``ha_sensor`` and ``resource_id`` references the owning table (for
    ``ha_sensor``, an ``ha_entity_mappings.id``). ``permission`` is ``view``
    (read-only) or ``edit`` (full write access). The owner of a resource is
    always implicitly an editor — shares only grant access to others.
    """

    __tablename__ = "resource_shares"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    resource_type: Mapped[str] = mapped_column(Text)
    resource_id: Mapped[int] = mapped_column(INTEGER)
    shared_with_user_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("users.id", ondelete="CASCADE")
    )
    permission: Mapped[str] = mapped_column(
        Text, default="view", server_default=text("'view'")
    )
    created_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )

    shared_with: Mapped["User"] = relationship("User")

    __table_args__ = (
        CheckConstraint(
            "resource_type IN ('enclosure','reptile','feeder','ha_sensor','schedule')"
        ),
        CheckConstraint("permission IN ('view','edit')"),
        UniqueConstraint("resource_type", "resource_id", "shared_with_user_id"),
        Index("idx_resource_shares_user", "shared_with_user_id"),
    )

    user: Mapped["User"] = relationship()


class ShoppingListItem(Base):
    """A per-keeper shopping list entry.

    Either references a feeder size (auto-listed when its stock falls to
    ``FeederStock.low_stock_at``) or is a free-form ``custom_name`` entry.
    ``feeder_size_id`` is ON DELETE SET NULL so manual items survive feeder
    deletion.
    """

    __tablename__ = "shopping_list_items"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("users.id", ondelete="CASCADE")
    )
    feeder_size_id: Mapped[int | None] = mapped_column(
        INTEGER, ForeignKey("feeder_sizes.id", ondelete="SET NULL"), nullable=True
    )
    custom_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    supplier: Mapped[str | None] = mapped_column(Text, nullable=True)
    location: Mapped[str | None] = mapped_column(Text, nullable=True)
    desired_qty: Mapped[int] = mapped_column(INTEGER, default=1, server_default=text("1"))
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    purchased: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("0")
    )
    created_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )

    owner: Mapped["User"] = relationship(back_populates="shopping_list_items")
    feeder_size: Mapped["FeederSize | None"] = relationship(
        back_populates="shopping_items"
    )

    __table_args__ = (
        Index("idx_shopping_list_items_owner", "owner_id"),
        Index("idx_shopping_list_items_purchased", "purchased"),
    )


class ShoppingQtyOverride(Base):
    """Per-user override of the order quantity for a feeder size.

    Used by the shopping list: an auto-listed size normally orders
    ``max_stock - stock`` (or ``low_stock_at``), but the user can pin a
    custom order quantity here. Composite PK on the (user, size) pair.
    """

    __tablename__ = "shopping_qty_overrides"

    user_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    feeder_size_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("feeder_sizes.id", ondelete="CASCADE"), primary_key=True
    )
    qty: Mapped[int] = mapped_column(INTEGER)

    __table_args__ = (CheckConstraint("qty > 0"),)

    user: Mapped["User"] = relationship(back_populates="shopping_qty_overrides")
    feeder_size: Mapped["FeederSize"] = relationship(
        back_populates="qty_overrides"
    )


class UserNotificationPref(Base):
    """Per-keeper opt-in/out for notifications on a single resource.

    ``resource_type`` is ``'enclosure'`` or ``'reptile'`` and
    ``resource_id`` references the matching table's primary key (no FK
    constraint, so deleting a resource just orphans the pref row; the
    unique triple keeps one row per (user, resource) pair). A missing row
    means *enabled*: the scheduler only suppresses a keeper's alerts for a
    resource when an explicit row with ``enabled = 0`` exists.
    """

    __tablename__ = "user_notification_prefs"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    resource_type: Mapped[str] = mapped_column(Text)
    resource_id: Mapped[int] = mapped_column(INTEGER)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("1"))

    __table_args__ = (
        CheckConstraint("resource_type IN ('enclosure','reptile')"),
        UniqueConstraint("user_id", "resource_type", "resource_id"),
        Index("idx_user_notification_prefs_user", "user_id"),
        Index(
            "idx_user_notification_prefs_resource",
            "resource_type",
            "resource_id",
        ),
    )

    user: Mapped["User"] = relationship(back_populates="notification_prefs")


class PushSubscription(Base):
    """One browser/device Web Push subscription (v1.2.0).

    ``endpoint`` is the push-service URL the browser registered; ``p256dh``
    and ``auth`` are the browser's public key material needed to encrypt a
    payload for it. ``device_label`` is a user-supplied name ("Pixel on the
    shelf") shown in Settings → Device so a keeper can tell subscriptions
    apart and remove the right one. The endpoint is unique: re-subscribing
    the same browser refreshes the row in place instead of stacking dupes.
    """

    __tablename__ = "push_subscriptions"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    endpoint: Mapped[str] = mapped_column(Text, unique=True)
    p256dh: Mapped[str] = mapped_column(Text)
    auth: Mapped[str] = mapped_column(Text)
    device_label: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )

    __table_args__ = (Index("idx_push_subscriptions_user", "user_id"),)

    user: Mapped["User"] = relationship()


class PasswordResetOTP(Base):
    """One-shot 6-digit code for the forgot-password flow.

    The code is stored argon2id-hashed (never plaintext) with a 15-minute UTC
    expiry and a per-code attempt counter (max 5). Requesting a new code
    deletes the user's outstanding ones, so only the latest email is valid.
    """

    __tablename__ = "password_reset_otps"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        INTEGER, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    otp_hash: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[str] = mapped_column(Text)  # UTC, YYYY-MM-DDTHH:MM:SS.mmmZ
    attempts: Mapped[int] = mapped_column(
        INTEGER, default=0, server_default=text("0"), nullable=False
    )
    created_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )

    __table_args__ = (
        Index("idx_password_reset_otps_user", "user_id"),
    )

    user: Mapped["User"] = relationship()


class EmailSettings(Base):
    """SMTP configuration for outbound email (password-reset OTPs).

    Exactly one row (id=1), mirroring HASettings. ``host`` empty/absent =
    fall back to the SMTP_* environment variables in app/config.py; with
    neither configured the forgot-password flow is disabled and the UI tells
    users to contact an admin. ``password_ciphertext`` is Fernet-encrypted at
    rest with the same data-volume key as the HA token (app/ha.py).
    """

    __tablename__ = "email_settings"

    id: Mapped[int] = mapped_column(INTEGER, primary_key=True)
    host: Mapped[str | None] = mapped_column(Text, nullable=True)
    port: Mapped[int | None] = mapped_column(INTEGER, nullable=True)
    user: Mapped[str | None] = mapped_column(Text, nullable=True)
    password_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    from_addr: Mapped[str | None] = mapped_column(Text, nullable=True)
    use_tls: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("1"), nullable=False
    )
    updated_at: Mapped[str] = mapped_column(
        Text, default=utcnow, server_default=UTC_NOW, insert_default=UTC_NOW
    )

    __table_args__ = (CheckConstraint("id = 1"),)

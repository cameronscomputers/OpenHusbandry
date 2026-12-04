"""Per-keeper ownership, transfers, sold status, sharing, and locations

Adds owner_id (FK -> users.id, ON DELETE SET NULL) to enclosures, reptiles
and feeder_items, backfilling existing rows to the lowest-ID admin user.
Extends the reptile status check to include 'sold' (and adds
status_notes/status_date), and the event type check to include 'transfer'.
Adds storage_location to feeder_items and creates the resource_shares table
used to grant other users view/edit access to a resource.

reptiles and events are rebuilt (create-new / copy / drop / rename) because
SQLite cannot ALTER a CHECK constraint. No rows are lost.

Revision ID: 0008_keeper_ownership
Revises: 0007_ha_display_name
Create Date: 2026-12-03

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0008_keeper_ownership"
down_revision: Union[str, None] = "0007_ha_display_name"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    """True if ``column`` already exists on ``table`` in the live schema."""
    rows = op.get_bind().execute(sa.text(f"PRAGMA table_info({table})")).fetchall()
    return any(row[1] == column for row in rows)


def _has_table(table: str) -> bool:
    """True if ``table`` already exists in the live schema."""
    insp = sa.inspect(op.get_bind())
    return table in insp.get_table_names() + insp.get_view_names()


def _has_index(table: str, index: str) -> bool:
    """True if index ``index`` already exists on ``table``."""
    rows = op.get_bind().execute(sa.text(f"PRAGMA index_list({table})")).fetchall()
    return any(name == index for name in rows)


def upgrade() -> None:
    # The Alembic connection never enables foreign_keys (the app engine's
    # connect listener does not apply here), so dropping and re-creating
    # parent tables below cannot cascade into children. Set explicitly for
    # clarity; no-op inside this transaction if already off.
    op.execute("PRAGMA foreign_keys=OFF")

    # SQLite auto-commits each DDL statement, so an earlier failed run of
    # this migration can leave partial DDL behind (e.g. a column added but
    # the version stamp never applied). Guard every additive step against
    # that state so the migration is safe to re-run.
    if not _has_column("enclosures", "owner_id"):
        # --- enclosures: owner_id ---------------------------------------
        # No ForeignKey here: SQLite's ALTER TABLE ADD COLUMN cannot carry
        # constraint clauses (Alembic raises NotImplementedError). The FK is
        # enforced at the ORM level (models.py) and via app logic.
        op.add_column(
            "enclosures",
            sa.Column("owner_id", sa.INTEGER(), nullable=True),
        )

    if not _has_column("feeder_items", "owner_id"):
        # Plain column: SQLite's ALTER TABLE ADD COLUMN cannot carry FK clauses
        # (see enclosures above). FK enforced at the ORM level.
        op.add_column(
            "feeder_items",
            sa.Column("owner_id", sa.INTEGER(), nullable=True),
        )
    if not _has_column("feeder_items", "storage_location"):
        op.add_column(
            "feeder_items", sa.Column("storage_location", sa.Text(), nullable=True)
        )

    # --- reptiles: rebuild (owner_id, status_notes, status_date,
    # status check widened to include 'sold') ----------------------------
    op.execute("DROP TABLE IF EXISTS reptiles_new")
    op.execute(
        """
        CREATE TABLE reptiles_new (
            id INTEGER NOT NULL,
            name TEXT NOT NULL,
            species TEXT NOT NULL,
            morph TEXT,
            sex TEXT,
            hatch_date TEXT,
            acquired_date TEXT,
            enclosure_id INTEGER,
            owner_id INTEGER,
            photo_path TEXT,
            status TEXT DEFAULT 'active' NOT NULL,
            status_notes TEXT,
            status_date TEXT,
            notes TEXT,
            created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%F','now')) NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (name),
            CHECK (sex IN ('male','female','unknown')),
            CHECK (status IN ('active','sold','deceased')),
            FOREIGN KEY (enclosure_id) REFERENCES enclosures (id) ON DELETE SET NULL,
            FOREIGN KEY (owner_id) REFERENCES users (id) ON DELETE SET NULL
        )
        """
    )
    # Copy the intersection of the new table's columns with whatever the
    # source table actually has: on a first run the new columns are absent
    # (they default), on a re-run they exist and their values are preserved
    # instead of being nulled.
    src_cols = [
        r[1]
        for r in op.get_bind().execute(sa.text("PRAGMA table_info(reptiles)")).fetchall()
    ]
    reptile_cols = [
        c
        for c in (
            "id", "name", "species", "morph", "sex", "hatch_date",
            "acquired_date", "enclosure_id", "owner_id", "photo_path",
            "status", "status_notes", "status_date", "notes", "created_at",
        )
        if c in src_cols
    ]
    col_list = ", ".join(reptile_cols)
    op.execute(
        f"INSERT INTO reptiles_new ({col_list}) SELECT {col_list} FROM reptiles"
    )
    op.execute("DROP TABLE reptiles")
    op.execute("ALTER TABLE reptiles_new RENAME TO reptiles")
    if not _has_index("reptiles", "idx_reptiles_enclosure"):
        op.execute(
            "CREATE INDEX idx_reptiles_enclosure ON reptiles (enclosure_id) "
            "WHERE status = 'active'"
        )
    # Only backfill rows that never had an owner, so a re-run cannot
    # clobber ownership that was already assigned.
    op.execute(
        "UPDATE reptiles SET owner_id = (SELECT id FROM users "
        "WHERE role = 'admin' ORDER BY id LIMIT 1) WHERE owner_id IS NULL"
    )

    # --- events: rebuild (event_type check widened to include
    # 'transfer') ---------------------------------------------------------
    op.execute('DROP TABLE IF EXISTS "events_new"')
    op.execute(
        """
        CREATE TABLE "events_new" (
            id INTEGER NOT NULL,
            reptile_id INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            occurred_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')) NOT NULL,
            notes TEXT,
            user_id INTEGER,
            PRIMARY KEY (id),
            CHECK (event_type IN ('shed_pre','shed_complete','shed_incomplete','substrate_change','fecal','vet','health_note','medication','cleaning','handling','water_change','transfer')),
            FOREIGN KEY (reptile_id) REFERENCES reptiles (id) ON DELETE CASCADE,
            FOREIGN KEY (user_id) REFERENCES users (id)
        )
        """
    )
    op.execute(
        "INSERT INTO events_new (id, reptile_id, event_type, occurred_at, notes, user_id) "
        "SELECT id, reptile_id, event_type, occurred_at, notes, user_id FROM events"
    )
    op.execute("DROP TABLE events")
    op.execute("ALTER TABLE events_new RENAME TO events")
    if not _has_index("events", "idx_events_reptile_time"):
        op.execute(
            "CREATE INDEX idx_events_reptile_time ON events (reptile_id, occurred_at DESC)"
        )

    # --- backfill owner_id on the tables that kept their shape ----------
    op.execute(
        "UPDATE enclosures SET owner_id = (SELECT id FROM users "
        "WHERE role = 'admin' ORDER BY id LIMIT 1)"
    )
    op.execute(
        "UPDATE feeder_items SET owner_id = (SELECT id FROM users "
        "WHERE role = 'admin' ORDER BY id LIMIT 1)"
    )

    # --- resource_shares -------------------------------------------------
    if not _has_table("resource_shares"):
        op.create_table(
            "resource_shares",
            sa.Column("id", sa.INTEGER(), primary_key=True),
            sa.Column("resource_type", sa.Text(), nullable=False),
            sa.Column("resource_id", sa.INTEGER(), nullable=False),
            sa.Column(
                "shared_with_user_id",
                sa.INTEGER(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "permission",
                sa.Text(),
                server_default=sa.text("'view'"),
                nullable=False,
            ),
            sa.Column(
                "created_at",
                sa.Text(),
                # Parenthesize: SQLite requires function-call DEFAULTs in parens
                server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ','now'))"),
                nullable=False,
            ),
            sa.CheckConstraint("resource_type IN ('enclosure','reptile','feeder')"),
            sa.CheckConstraint("permission IN ('view','edit')"),
            sa.UniqueConstraint("resource_type", "resource_id", "shared_with_user_id"),
        )
    if not _has_index("resource_shares", "idx_resource_shares_user"):
        op.create_index(
            "idx_resource_shares_user",
            "resource_shares",
            ["shared_with_user_id"],
        )


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    op.drop_index("idx_resource_shares_user", table_name="resource_shares")
    op.drop_table("resource_shares")

    # --- events: rebuild back to the 11-type check -----------------------
    op.execute(
        """
        CREATE TABLE "events_old" (
            id INTEGER NOT NULL,
            reptile_id INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            occurred_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')) NOT NULL,
            notes TEXT,
            user_id INTEGER,
            PRIMARY KEY (id),
            CHECK (event_type IN ('shed_pre','shed_complete','shed_incomplete','substrate_change','fecal','vet','health_note','medication','cleaning','handling','water_change')),
            FOREIGN KEY (reptile_id) REFERENCES reptiles (id) ON DELETE CASCADE,
            FOREIGN KEY (user_id) REFERENCES users (id)
        )
        """
    )
    op.execute(
        "INSERT INTO events_old (id, reptile_id, event_type, occurred_at, notes, user_id) "
        "SELECT id, reptile_id, event_type, occurred_at, notes, user_id FROM events"
    )
    op.execute("DROP TABLE events")
    op.execute("ALTER TABLE events_old RENAME TO events")
    op.execute(
        "CREATE INDEX idx_events_reptile_time ON events (reptile_id, occurred_at DESC)"
    )

    # --- reptiles: rebuild back to the 2-status check ---------------------
    op.execute(
        """
        CREATE TABLE reptiles_old (
            id INTEGER NOT NULL,
            name TEXT NOT NULL,
            species TEXT NOT NULL,
            morph TEXT,
            sex TEXT,
            hatch_date TEXT,
            acquired_date TEXT,
            enclosure_id INTEGER,
            photo_path TEXT,
            status TEXT DEFAULT 'active' NOT NULL,
            notes TEXT,
            created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%F','now')) NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (name),
            CHECK (sex IN ('male','female','unknown')),
            CHECK (status IN ('active','deceased')),
            FOREIGN KEY(enclosure_id) REFERENCES enclosures (id) ON DELETE SET NULL
        )
        """
    )
    op.execute(
        """
        INSERT INTO reptiles_old (
            id, name, species, morph, sex, hatch_date, acquired_date,
            enclosure_id, photo_path, status, notes, created_at
        )
        SELECT
            id, name, species, morph, sex, hatch_date, acquired_date,
            enclosure_id, photo_path, status, notes, created_at
        FROM reptiles
        """
    )
    op.execute("DROP TABLE reptiles")
    op.execute("ALTER TABLE reptiles_old RENAME TO reptiles")
    op.execute(
        "CREATE INDEX idx_reptiles_enclosure ON reptiles (enclosure_id) "
        "WHERE status = 'active'"
    )

    op.drop_column("feeder_items", "storage_location")
    op.drop_column("feeder_items", "owner_id")
    op.drop_column("enclosures", "owner_id")

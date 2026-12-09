"""Per-owner reptile name uniqueness

Replaces the global UNIQUE(name) on reptiles with the composite
UNIQUE(owner_id, name): two keepers may both have a reptile called "Ziggy",
but a single keeper cannot. SQLite treats NULL owner_id values as distinct
in UNIQUE constraints, so ownerless reptiles may share names.

reptiles is rebuilt (create-new / copy / drop / rename) because SQLite
cannot ALTER a UNIQUE constraint. No rows are lost.

Revision ID: 0013_reptile_owner_name_unique
Revises: 0012_alert_silenced
Create Date: 2026-12-08

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0013_reptile_owner_name_unique"
down_revision: Union[str, None] = "0012_alert_silenced"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Every column of reptiles, in table order — used for the copy step.
_REPTILE_COLS = (
    "id", "name", "species", "morph", "sex", "hatch_date",
    "acquired_date", "enclosure_id", "owner_id", "photo_path",
    "status", "status_notes", "status_date", "notes", "created_at",
)

_CREATE_NEW = """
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
        CONSTRAINT uq_reptiles_owner_name UNIQUE (owner_id, name),
        CHECK (sex IN ('male','female','unknown')),
        CHECK (status IN ('active','sold','deceased')),
        FOREIGN KEY (enclosure_id) REFERENCES enclosures (id) ON DELETE SET NULL,
        FOREIGN KEY (owner_id) REFERENCES users (id) ON DELETE SET NULL
    )
"""

_CREATE_OLD = """
    CREATE TABLE reptiles_old (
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


def _reptiles_sql() -> str:
    """The live CREATE TABLE statement for reptiles, or '' if absent."""
    row = op.get_bind().execute(
        sa.text(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'reptiles'"
        )
    ).fetchone()
    return row[0] if row else ""


def _has_index(table: str, index: str) -> bool:
    """True if index ``index`` already exists on ``table``."""
    rows = op.get_bind().execute(sa.text(f"PRAGMA index_list({table})")).fetchall()
    return any(name == index for name in rows)


def _copy_reptiles(target: str) -> None:
    """Copy reptiles -> ``target`` over the intersection of columns, so a
    re-run after a partially applied DDL preserves existing values."""
    src_cols = {
        r[1]
        for r in op.get_bind().execute(sa.text("PRAGMA table_info(reptiles)")).fetchall()
    }
    cols = [c for c in _REPTILE_COLS if c in src_cols]
    col_list = ", ".join(cols)
    op.execute(f"INSERT INTO {target} ({col_list}) SELECT {col_list} FROM reptiles")


def upgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    # The composite constraint already means this ran to completion — safe on
    # re-run. A failed run leaves the old table behind (the version stamp was
    # never applied) and the rebuild simply re-creates it.
    if "uq_reptiles_owner_name" not in _reptiles_sql():
        op.execute("DROP TABLE IF EXISTS reptiles_new")
        op.execute(_CREATE_NEW)
        _copy_reptiles("reptiles_new")
        op.execute("DROP TABLE reptiles")
        op.execute("ALTER TABLE reptiles_new RENAME TO reptiles")
    if not _has_index("reptiles", "idx_reptiles_enclosure"):
        op.execute(
            "CREATE INDEX idx_reptiles_enclosure ON reptiles (enclosure_id) "
            "WHERE status = 'active'"
        )


def downgrade() -> None:
    op.execute("PRAGMA foreign_keys=OFF")

    # Back to a single global name; fails if two reptiles now share a name
    # (which the new constraint would have prevented only per-owner).
    if "UNIQUE (name)" not in _reptiles_sql().replace("unique (name)", "UNIQUE (name)"):
        op.execute("DROP TABLE IF EXISTS reptiles_old")
        op.execute(_CREATE_OLD)
        _copy_reptiles("reptiles_old")
        op.execute("DROP TABLE reptiles")
        op.execute("ALTER TABLE reptiles_old RENAME TO reptiles")
    if not _has_index("reptiles", "idx_reptiles_enclosure"):
        op.execute(
            "CREATE INDEX idx_reptiles_enclosure ON reptiles (enclosure_id) "
            "WHERE status = 'active'"
        )

"""Stock movements: add 'replacement' to the reason check set

Completing a bulb-replacement cycle can now deduct inventory (the
"Deduct stock" checkbox on the done form), recorded as a stock movement
with reason 'replacement'. SQLite cannot ALTER a CHECK in place, so
stock_movements is rebuilt and its data copied (same staging pattern as
0003/0004/0027). No table references stock_movements, so nothing else
needs restaging; the ``feeding_id`` FK to feedings is re-declared inline
with its original constraint name.

Revision ID: 0028_stock_movement_replacement
Revises: 0027_bulb_replacement
Create Date: 2026-12-20

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0028_stock_movement_replacement"
down_revision: Union[str, None] = "0027_bulb_replacement"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

REASON_CHECK = (
    "reason IN ('restock','feeding','waste','correction','replacement')"
)
PREV_REASON_CHECK = "reason IN ('restock','feeding','waste','correction')"


def _rebuild_stock_movements(reason_check: str) -> None:
    """Recreate stock_movements with a new reason CHECK, copying all rows.

    Drop leftover staging first so a re-run after a partial failure can
    rebuild cleanly.
    """
    op.execute("DROP TABLE IF EXISTS stock_movements_replacement")

    op.execute(
        f"""
        CREATE TABLE stock_movements_replacement (
            id INTEGER NOT NULL,
            feeder_size_id INTEGER NOT NULL,
            delta INTEGER NOT NULL,
            reason TEXT NOT NULL,
            feeding_id INTEGER,
            user_id INTEGER,
            note TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY (id),
            CHECK ({reason_check}),
            FOREIGN KEY (feeder_size_id) REFERENCES feeder_sizes (id) ON DELETE CASCADE,
            CONSTRAINT fk_movements_feeding FOREIGN KEY (feeding_id) REFERENCES feedings (id) ON DELETE SET NULL,
            FOREIGN KEY (user_id) REFERENCES users (id)
        )
        """
    )
    op.execute(
        "INSERT INTO stock_movements_replacement (id, feeder_size_id, delta,"
        " reason, feeding_id, user_id, note, created_at)"
        " SELECT id, feeder_size_id, delta, reason, feeding_id, user_id,"
        " note, created_at FROM stock_movements"
    )
    op.execute("DROP TABLE stock_movements")
    op.execute("ALTER TABLE stock_movements_replacement RENAME TO stock_movements")

    # Indexes do not survive a table rebuild.
    op.execute(
        "CREATE INDEX idx_stock_movements_size_time"
        " ON stock_movements (feeder_size_id, created_at DESC)"
    )


def upgrade() -> None:
    _rebuild_stock_movements(REASON_CHECK)


def downgrade() -> None:
    _rebuild_stock_movements(PREV_REASON_CHECK)

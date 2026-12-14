"""Re-anchor schedules.next_due_at to local midnight

Rows written before this revision stored ``schedules.next_due_at`` as the
UTC instant at midnight of the due date (e.g. 2026-12-13T00:00:00.000Z).
Converting that back to the viewer's timezone (America/Toronto, UTC-5)
landed on the *previous* calendar day, so the UI showed a due date one day
early and the overdue engine fired a day early too.

This revision rewrites every UTC-midnight value to the same calendar date's
LOCAL midnight expressed in UTC (2026-12-13T05:00:00.000Z for Toronto),
matching the storage convention introduced in app/routers/schedules.py.
Only rows whose timestamp is exactly UTC midnight are touched; anything
already carrying a non-zero time-of-day is left alone.

Revision ID: 0023_due_local_midnight
Revises: 0022_defaults_and_weekdays
Create Date: 2026-12-13

"""
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0023_due_local_midnight"
down_revision: Union[str, None] = "0022_defaults_and_weekdays"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    from app.timeutil import local_tz

    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, next_due_at FROM schedules")).fetchall()
    tz = local_tz()
    for row_id, ts in rows:
        if not ts.endswith("T00:00:00.000Z"):
            # Not a UTC-midnight value written by the old code; leave it.
            continue
        day = datetime.fromisoformat(ts.replace("Z", "+00:00")).date()
        local = datetime(day.year, day.month, day.day, tzinfo=tz)
        new_ts = (
            local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        )
        bind.execute(
            sa.text("UPDATE schedules SET next_due_at = :ts WHERE id = :id"),
            {"ts": new_ts, "id": row_id},
        )


def downgrade() -> None:
    from app.timeutil import utc_to_local_date

    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, next_due_at FROM schedules")).fetchall()
    for row_id, ts in rows:
        day = utc_to_local_date(ts)
        if day is None:
            continue
        bind.execute(
            sa.text("UPDATE schedules SET next_due_at = :ts WHERE id = :id"),
            {"ts": f"{day.isoformat()}T00:00:00.000Z", "id": row_id},
        )
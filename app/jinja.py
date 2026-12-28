"""Shared Jinja2 templates environment for the whole app.

Every router and ``main.py`` must use the single ``templates`` instance
here. Each ``Jinja2Templates`` object wraps its own Jinja2 ``Environment``,
so filters registered on one instance (``fmt_date`` / ``fmt_datetime`` /
``date_input`` below) would be missing from per-router instances — and
``base.html`` uses both, which would 500 every page.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi.templating import Jinja2Templates

from .timeutil import local_tz

templates = Jinja2Templates(directory="app/templates")

_css_path = Path("app/static/css/app.css")


def asset_v() -> str:
    """Cache-busting query string for static assets.

    Derived from the compiled stylesheet's mtime, so every CSS rebuild
    (container build or local ``npm run build``) rotates the value and
    browsers fetch the fresh file instead of serving a stale cached copy.
    A missing file (e.g. a bare checkout without ``npm run build``)
    degrades to a stable '0' — cache-busting then only kicks in once the
    CSS exists, which is fine.
    """
    try:
        return str(int(_css_path.stat().st_mtime))
    except OSError:
        return "0"


templates.env.globals["asset_v"] = asset_v


def _ha_connected() -> bool:
    """Jinja global: is Home Assistant configured (non-empty base URL)?

    Local DB check only — never calls HA, so it is safe to evaluate on
    every page render for the nav. A context variable passed by a router
    (e.g. ``/profile``) takes precedence over this global.
    """
    from .database import SessionLocal
    from .models import HASettings

    with SessionLocal() as db:
        row = db.get(HASettings, 1)
        return bool(row and row.base_url and row.base_url.strip())


templates.env.globals["ha_connected"] = _ha_connected

# Footer / About version (see app/config.py — bump on every release).
from .config import APP_VERSION  # noqa: E402

templates.env.globals["app_version"] = APP_VERSION


def _parse_stored(value: str | None) -> datetime | None:
    """Parse a stored UTC ISO string (``YYYY-MM-DDTHH:MM:SS.fffZ`` or
    date-only ``YYYY-MM-DD``) into a timezone-aware UTC datetime."""
    if not value:
        return None
    text = value.strip()
    if len(text) == 10:
        # Date-only values are calendar dates picked in the viewer's local
        # timezone (the manual form stores bare dates); anchor to local
        # midnight, mirroring how the importer stores HP dates.
        try:
            return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=local_tz())
        except ValueError:
            return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def fmt_date(value: str | None) -> str:
    """A stored UTC date or timestamp rendered in the viewer's local timezone
    as ``MM/dd/yyyy``. Empty string when missing or unparseable."""
    dt = _parse_stored(value)
    if dt is None:
        return ""
    return dt.astimezone(local_tz()).strftime("%m/%d/%Y")


def date_input(value: str | None) -> str:
    """A stored UTC date or timestamp rendered as the viewer's local
    ``YYYY-MM-DD`` for ``<input type="date">`` values, which reject full
    ISO timestamps. Empty string when missing or unparseable."""
    dt = _parse_stored(value)
    if dt is None:
        return ""
    return dt.astimezone(local_tz()).strftime("%Y-%m-%d")


def fmt_datetime(value: str | None) -> str:
    """A stored UTC date or timestamp rendered in the viewer's local timezone
    as ``MM/dd/yyyy hh:mm AM/PM``. Empty string when missing or unparseable."""
    dt = _parse_stored(value)
    if dt is None:
        return ""
    local = dt.astimezone(local_tz())
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{local:%m/%d/%Y} {hour}:{local:%M} {local:%p}"


# Scheduler alert text embeds due dates as ``(due YYYY-MM-DD)`` (see
# scheduler.run_alert_checks); the ``due`` prefix is optional for robustness.
_DUE_ISO_RE = re.compile(r"\((due\s+)?(\d{4})-(\d{2})-(\d{2})\)")


def fmt_alert_message(message: str | None) -> str:
    """Humanize scheduler-generated alert text for display.

    - ``(due YYYY-MM-DD)`` → ``(due MM/DD/YYYY)`` to match the rest of the UI
    - legacy ``Every 1 weeks`` schedule names → ``Weekly``
    """
    if not message:
        return ""
    message = _DUE_ISO_RE.sub(
        lambda m: f"(due {m.group(3)}/{m.group(4)}/{m.group(2)})", message
    )
    return message.replace("Every 1 weeks", "Weekly")


def money(value: float | int | None) -> str:
    """A dollar amount rendered as ``$25.00`` (or ``$0.05`` etc. — always
    two decimals). Empty string when the price is unknown (None)."""
    if value is None:
        return ""
    return f"${float(value):,.2f}"


templates.env.filters["fmt_date"] = fmt_date
templates.env.filters["fmt_datetime"] = fmt_datetime
templates.env.filters["date_input"] = date_input
templates.env.filters["fmt_alert_message"] = fmt_alert_message
templates.env.filters["money"] = money

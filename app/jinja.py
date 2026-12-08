"""Shared Jinja2 templates environment for the whole app.

Every router and ``main.py`` must use the single ``templates`` instance
here. Each ``Jinja2Templates`` object wraps its own Jinja2 ``Environment``,
so filters registered on one instance (``fmt_date`` / ``fmt_datetime``
below) would be missing from per-router instances — and ``base.html``
uses both, which would 500 every page.
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi.templating import Jinja2Templates

from .timeutil import local_tz

templates = Jinja2Templates(directory="app/templates")


def _parse_stored(value: str | None) -> datetime | None:
    """Parse a stored UTC ISO string (``YYYY-MM-DDTHH:MM:SS.fffZ`` or
    date-only ``YYYY-MM-DD``) into a timezone-aware UTC datetime."""
    if not value:
        return None
    text = value.strip()
    if len(text) == 10:
        try:
            return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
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


def fmt_datetime(value: str | None) -> str:
    """A stored UTC date or timestamp rendered in the viewer's local timezone
    as ``MM/dd/yyyy hh:mm AM/PM``. Empty string when missing or unparseable."""
    dt = _parse_stored(value)
    if dt is None:
        return ""
    local = dt.astimezone(local_tz())
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{local:%m/%d/%Y} {hour}:{local:%M} {local:%p}"


templates.env.filters["fmt_date"] = fmt_date
templates.env.filters["fmt_datetime"] = fmt_datetime

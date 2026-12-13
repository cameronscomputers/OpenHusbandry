"""Time helpers.

All timestamps are stored in UTC, but form-level "today" guards (``max``
attributes, future-date validation) must use the viewer's local timezone
(``Settings.tz``) so a record can be dated today as the viewer sees it.
"""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .config import get_settings

_INPUT_FORMATS = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
)


def local_tz() -> ZoneInfo:
    return ZoneInfo(get_settings().tz)


def local_today() -> str:
    """Today's date in the viewer's local timezone, ``YYYY-MM-DD``."""
    return datetime.now(timezone.utc).astimezone(local_tz()).strftime("%Y-%m-%d")


def utc_to_local_date(utc_text: str | None) -> str:
    """The local calendar date (``YYYY-MM-DD``) a stored UTC timestamp falls
    on in the viewer's timezone — e.g. ``2026-12-13T02:00:00Z`` is Dec 12 in
    ``America/Toronto``. Returns ``""`` when the value is missing or
    unparseable."""
    if not utc_text:
        return ""
    try:
        dt = datetime.fromisoformat(utc_text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(local_tz()).strftime("%Y-%m-%d")


def local_now_input() -> str:
    """Now in the viewer's local timezone as a ``datetime-local`` value
    (``YYYY-MM-DDTHH:MM``), truncated to the minute."""
    now = datetime.now(timezone.utc).astimezone(local_tz())
    return now.replace(second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")


def utc_to_local_input(utc_text: str | None) -> str:
    """A stored UTC timestamp (``YYYY-MM-DDTHH:MM:SSZ``) rendered as a
    ``datetime-local`` input value (``YYYY-MM-DDTHH:MM``) in the viewer's
    local timezone, so an edit form prefilled with it round-trips without
    drift. Returns ``""`` when the value is missing or unparseable."""
    if not utc_text:
        return ""
    try:
        dt = datetime.fromisoformat(utc_text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(local_tz())
    return local.replace(second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")


def format_local_date(date_str: str) -> str:
    """A ``YYYY-MM-DD`` date rendered in the app's display format, e.g.
    ``12/08/2026`` (matches the ``fmt_date`` filter). The input is already a
    local date (see ``local_today()``), so no timezone conversion is applied —
    don't pipe these values through ``fmt_date``, which assumes UTC.
    Pre-formatted in routers so the template can render the value as-is."""
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").strftime("%m/%d/%Y")
    except ValueError:
        return date_str


def format_local_dt(utc_text: str | None) -> str:
    """A stored UTC timestamp (``YYYY-MM-DDTHH:MM:SS.fffZ``) rendered in the
    viewer's local timezone, e.g. ``Dec 4, 2026, 9:41 PM``.

    Returns ``""`` when the value is missing or unparseable. Pre-formatted in
    routers so the template can render the value as-is."""
    if not utc_text:
        return ""
    try:
        dt = datetime.fromisoformat(utc_text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(local_tz())
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{local:%b} {local.day}, {local:%Y}, {hour}:{local:%M} {local:%p}"


def is_future_date(date_str: str) -> bool:
    """True if a ``YYYY-MM-DD`` form value is strictly after local today."""
    if not date_str or len(date_str) != 10:
        return False
    return date_str > local_today()


def parse_local_datetime(value: str) -> datetime | None:
    """Parse a date or datetime form value as a timezone-aware datetime in the
    viewer's local timezone. Date-only values are local midnight. ``None`` if
    the value is empty or unparseable."""
    value = value.strip()
    if not value:
        return None
    for fmt in _INPUT_FORMATS:
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=local_tz())
        except ValueError:
            continue
    return None


def is_future_local(dt: datetime) -> bool:
    """True if a local-tz aware datetime is strictly in the future (minute
    resolution: the current minute is allowed)."""
    return dt > datetime.now(timezone.utc).astimezone(local_tz()).replace(second=0, microsecond=0)

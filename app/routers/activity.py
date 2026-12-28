"""The unified "Log activity" page (one destination for daily care logging).

A dropdown picks the target type — Reptile or Enclosure — and the page shows
the activities that apply to it: feeding for reptiles, bulb change for
enclosures. Kept as one page (rather than per-activity links) so more
enclosure activities can slot in later without new navigation.

Both sections submit to the *existing* endpoints (``POST /feedings`` and
``POST /enclosures/{id}/bulb-change``), so stock deduction, schedule
re-anchoring, and all validation live in exactly one place — this page is
only a front door.
"""
from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import (
    FLASH_COOKIE,
    get_all_keepers,
    get_current_user,
    get_flash,
)
from ..config import get_settings
from ..database import get_db
from ..models import Enclosure, FeederSize, Reptile, User
from ..scoping import scoped_edit_filter
from ..timeutil import local_today
from .feeders import _size_label
from .feedings import (
    ACCEPTED_OPTIONS,
    FEED_TYPES,
    _last_feeding,
    _reptile_options,
    _size_options,
    _untracked_size_ids,
)

from ..jinja import templates  # shared env — see app/jinja.py

router = APIRouter()


def _login_redirect() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


def _render(request: Request, template: str, context: dict):
    """Render a page and clear the one-shot flash cookie (same pattern as /profile)."""
    flash = get_flash(request)
    response = templates.TemplateResponse(request, template, {**context, "flash": flash})
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


@router.get("/activity")
def activity_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    all_keepers: bool = Depends(get_all_keepers),
):
    if user is None:
        return _login_redirect()

    reptile_options = _reptile_options(db, user, all_keepers)
    # Category-scoped per section: the feeding form offers prey/diet sizes
    # only, the bulb-change form only "Bulb"-category sizes (both matched
    # case-insensitively inside _size_options).
    sizes = _size_options(db, user, all_keepers, exclude_category="Bulb")
    bulb_sizes = _size_options(db, user, all_keepers, category="Bulb")

    # Client-side prefill for the feeding form: each reptile's last feeding,
    # falling back to the profile's default feeder when there's none.
    prefill_by_reptile = {}
    default_by_reptile = {}
    for rid, _name in reptile_options:
        last = _last_feeding(db, rid)
        if last is not None:
            prefill_by_reptile[rid] = {
                "size_id": last.feeder_size_id,
                "count": last.count,
                "accepted": last.accepted,
                "feed_type": last.feed_type or "",
                "assisted": bool(last.assisted),
            }
        reptile = db.get(Reptile, rid)
        if reptile is not None and reptile.default_feeder_size_id is not None:
            default_by_reptile[rid] = {
                "size_id": reptile.default_feeder_size_id,
                "qty": reptile.default_feeder_qty,
            }

    # Enclosures the user may edit, each with its configured lamps — picking
    # an enclosure prefills the bulb size from its first lamp (same behavior
    # as the bulk bulb-change card).
    enc_query = select(Enclosure).order_by(Enclosure.name)
    enc_scope = scoped_edit_filter(Enclosure, user, db, "enclosure", all_keepers)
    if enc_scope is not None:
        enc_query = enc_query.where(enc_scope)
    selectable_bulb_ids = {sid for sid, _ in bulb_sizes}
    enclosure_options = []
    lamps_by_enclosure = {}
    for e in db.scalars(enc_query).all():
        lamp_prefill = None
        lamps = []
        for l in sorted(e.lamps, key=lambda lamp: lamp.name.lower()):
            size = db.get(FeederSize, l.bulb_size_id) if l.bulb_size_id else None
            if size is not None and size.id in selectable_bulb_ids:
                lamps.append({"size_id": size.id, "size_label": _size_label(size)})
                if lamp_prefill is None:
                    lamp_prefill = size.id
        if lamps:
            lamps_by_enclosure[e.id] = lamps
        enclosure_options.append((e.id, e.name))

    return _render(
        request,
        "activity.html",
        {
            "user": user,
            "settings": get_settings(),
            "reptiles": reptile_options,
            "sizes": sizes,
            "bulb_sizes": bulb_sizes,
            "enclosures": enclosure_options,
            "untracked_size_ids": _untracked_size_ids(db),
            "prefill_by_reptile": prefill_by_reptile,
            "default_by_reptile": default_by_reptile,
            "lamps_by_enclosure": lamps_by_enclosure,
            "accepted_options": ACCEPTED_OPTIONS,
            "feed_types": FEED_TYPES,
            "today": local_today(),
        },
    )

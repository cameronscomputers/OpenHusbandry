"""Web Push notifications (v1.2.0): device page + subscription management.

All routes are scoped to the logged-in user — install/push are per-device,
per-user actions, so even viewers may manage them. The page
(``/settings/notifications``, merged with Home Assistant in v1.2.2) covers
both the PWA install affordances and the push opt-in; the ``/push/*`` JSON
endpoints are what the service worker / browser call:

- ``GET  /push/vapid-public-key`` — the server's VAPID public key (auto-generated
  on first use, persisted in ``data_dir``; see app/webpush.py).
- ``POST /push/subscribe`` — store a browser PushSubscription (upsert on endpoint).
- ``POST /push/unsubscribe`` — remove one of the user's subscriptions.
- ``POST /push/test`` — send a test notification to every subscription of the user.

Push delivery itself is best-effort (app/webpush.py): dead subscriptions
(HTTP 404/410) are pruned automatically.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import FLASH_COOKIE, get_current_user, get_flash
from ..database import get_db
from ..models import PushSubscription, User
from ..webpush import send_to_user, vapid_public_key

from .ha import _page_context  # HA section of the merged notifications page

from ..jinja import templates  # shared env — see app/jinja.py

router = APIRouter()


def _require_user_json(user: User | None) -> JSONResponse | None:
    """401 JSON for the API endpoints when there is no session."""
    if user is None:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    return None


def _is_secure(request: Request) -> bool:
    """Did the browser reach us over a secure context (HTTPS or localhost)?

    The device page renders a push section only when the browser would allow
    service workers; behind a reverse proxy (NPM, Caddy, Cloudflare Tunnel)
    the hop to the container is plain HTTP, so trust ``X-Forwarded-Proto``
    when the proxy sets it. Localhost is exempt in browsers regardless of
    scheme, so it counts as secure too. This is a best-effort server-side
    guess — the client re-checks ``window.isSecureContext`` at runtime.
    """
    proto = request.headers.get("x-forwarded-proto", "")
    if proto:
        # Proxies may append a chain; the client's protocol is the first hop.
        return proto.split(",")[0].strip().lower() == "https"
    host = (request.url.hostname or "").lower()
    return request.url.scheme == "https" or host in ("localhost", "127.0.0.1", "::1")


@router.get("/settings/notifications")
def notifications_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    """Settings → Notifications & Integrations: PWA install, push, Home
    Assistant (all roles). Merges the old ``/settings/device`` and
    ``/settings/ha`` pages (v1.2.2) — push context here, HA context via
    ``ha._page_context`` (which scopes enclosures/mappings per user)."""
    if user is None:
        return RedirectResponse("/login", status_code=303)
    subs = list(
        db.scalars(
            select(PushSubscription)
            .where(PushSubscription.user_id == user.id)
            .order_by(PushSubscription.created_at)
        )
    )
    context = _page_context(request, db, user, get_flash(request))
    context.update(
        {
            "subscriptions": subs,
            "secure": _is_secure(request),
        }
    )
    response = templates.TemplateResponse(
        request,
        "settings_notifications.html",
        context,
    )
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


@router.get("/settings/device")
def device_page_legacy(request: Request):
    """Old bookmark → merged Notifications & Integrations page."""
    return RedirectResponse("/settings/notifications", status_code=303)


@router.get("/push/vapid-public-key")
def vapid_key(
    user: User | None = Depends(get_current_user),
):
    """The VAPID public key the browser needs to subscribe (base64url)."""
    unauthorized = _require_user_json(user)
    if unauthorized is not None:
        return unauthorized
    return JSONResponse({"public_key": vapid_public_key()})


class SubscribeBody(BaseModel):
    endpoint: str
    keys: dict
    device_label: str | None = None


@router.post("/push/subscribe")
def push_subscribe(
    body: SubscribeBody,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    """Store (or refresh) one browser subscription for this user.

    The endpoint is unique, so re-subscribing the same browser updates the
    stored keys/label in place instead of stacking duplicate rows.
    """
    unauthorized = _require_user_json(user)
    if unauthorized is not None:
        return unauthorized
    endpoint = (body.endpoint or "").strip()
    p256dh = (body.keys.get("p256dh") or "").strip() if isinstance(body.keys, dict) else ""
    auth = (body.keys.get("auth") or "").strip() if isinstance(body.keys, dict) else ""
    if not endpoint.startswith("https://") or not p256dh or not auth:
        return JSONResponse({"error": "Invalid subscription payload."}, status_code=400)
    label = (body.device_label or "").strip() or None

    sub = db.scalar(select(PushSubscription).where(PushSubscription.endpoint == endpoint))
    if sub is None:
        sub = PushSubscription(
            user_id=user.id, endpoint=endpoint, p256dh=p256dh, auth=auth, device_label=label
        )
        db.add(sub)
    else:
        # Re-subscribe: refresh keys and claim ownership for this user.
        sub.user_id = user.id
        sub.p256dh = p256dh
        sub.auth = auth
        if label:
            sub.device_label = label
    db.commit()
    return JSONResponse({"ok": True, "id": sub.id})


class UnsubscribeBody(BaseModel):
    endpoint: str


@router.post("/push/unsubscribe")
def push_unsubscribe(
    body: UnsubscribeBody,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    """Remove one subscription — but only if it belongs to this user."""
    unauthorized = _require_user_json(user)
    if unauthorized is not None:
        return unauthorized
    sub = db.scalar(
        select(PushSubscription).where(
            PushSubscription.user_id == user.id,
            PushSubscription.endpoint == (body.endpoint or "").strip(),
        )
    )
    if sub is not None:
        db.delete(sub)
        db.commit()
    return JSONResponse({"ok": True})


@router.post("/push/test")
def push_test(
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    """Send a test notification to every subscription of the current user."""
    unauthorized = _require_user_json(user)
    if unauthorized is not None:
        return unauthorized
    sent = send_to_user(
        db,
        user,
        {
            "title": "OpenHusbandry test notification",
            "body": "Push notifications are working on this device. 🦎",
            "url": "/",
            "icon": "/static/img/icon-192.png",
        },
    )
    if sent == 0:
        return JSONResponse(
            {"error": "No active subscriptions to send to — enable push first."},
            status_code=400,
        )
    return JSONResponse({"ok": True, "sent": sent})
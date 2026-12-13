"""Web Push notification support (v1.2.0).

Self-hosted VAPID keys are auto-generated on first use and persisted in
``settings.data_dir`` (``vapid_private.pem`` + ``vapid_public.txt``), so
there is zero manual configuration. The public key is served to the browser
at ``GET /push/vapid-public-key``; subscriptions are stored in the
``push_subscriptions`` table and pushed to via ``send_to_user`` /
``send_to_users``.

Push delivery is best-effort: failures are logged, never raised. Subscriptions
that the push service rejects with 404/410 are removed automatically.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from py_vapid import Vapid
from pywebpush import WebPushException, webpush
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import PushSubscription, User

logger = logging.getLogger(__name__)

VAPID_PRIVATE_FILENAME = "vapid_private.pem"
VAPID_PUBLIC_FILENAME = "vapid_public.txt"
# Subject of the VAPID JWT. Push services only use this as a contact point;
# a mailto: URI is the conventional (and required-by-spec) form.
VAPID_SUBJECT = "mailto:admin@openhusbandry.local"


def _data_dir() -> Path:
    return Path(get_settings().data_dir)


def _private_key_path() -> Path:
    return _data_dir() / VAPID_PRIVATE_FILENAME


def _public_key_path() -> Path:
    return _data_dir() / VAPID_PUBLIC_FILENAME


def _generate_vapid_keys() -> tuple[bytes, str]:
    """Generate a fresh P-256 keypair. Returns (private PEM bytes, public raw b64url str)."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    # VAPID public key: uncompressed P-256 point, base64url-encoded (no padding).
    public_point = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    import base64

    public_b64url = base64.urlsafe_b64encode(public_point).decode().rstrip("=")
    return private_pem, public_b64url


def ensure_vapid_keys() -> tuple[str, str]:
    """Load (or create on first use) the VAPID keypair.

    Returns ``(private_pem_str, public_b64url)``. The private key file is
    written with 0600 permissions inside ``data_dir`` (already backed up with
    the rest of ``./data``); the public key is world-readable text.
    """
    priv_path = _private_key_path()
    pub_path = _public_key_path()
    if priv_path.exists() and pub_path.exists():
        try:
            private_pem = priv_path.read_text()
            public_b64url = pub_path.read_text().strip()
            return private_pem, public_b64url
        except OSError as exc:
            logger.warning("VAPID key files unreadable (%s) — regenerating", exc)
    private_pem, public_b64url = _generate_vapid_keys()
    _data_dir().mkdir(parents=True, exist_ok=True)
    priv_path.write_text(private_pem.decode())
    os.chmod(priv_path, 0o600)
    pub_path.write_text(public_b64url)
    logger.info("Generated new VAPID keypair in %s", _data_dir())
    return private_pem.decode(), public_b64url


def vapid_public_key() -> str:
    """Base64url-encoded uncompressed P-256 public key for the browser."""
    return ensure_vapid_keys()[1]


def _subscription_info(sub: PushSubscription) -> dict:
    return {
        "endpoint": sub.endpoint,
        "keys": {"p256dh": sub.p256dh, "auth": sub.auth},
    }


def send_to_subscription(db: Session, sub: PushSubscription, payload: dict) -> bool:
    """Send one push payload to one subscription.

    Returns True on success. Prunes the subscription row when the push service
    answers 404/410 (subscription expired or revoked). Never raises.
    """
    try:
        private_pem, _ = ensure_vapid_keys()
        # Parse the PEM ourselves and hand pywebpush a ready Vapid instance.
        # Passing the PEM *string* makes pywebpush route it to py_vapid's
        # Vapid.from_string(), which only understands RAW/DER base64url — a
        # PEM then fails with an OpenSSL "header too long" deserialization
        # error. A Vapid instance is used as-is (Vapid subclasses Vapid01,
        # which is what pywebpush isinstance-checks for).
        webpush(
            subscription_info=_subscription_info(sub),
            data=json.dumps(payload),
            vapid_private_key=Vapid.from_pem(private_pem.encode()),
            vapid_claims={"sub": VAPID_SUBJECT},
            # TTL 0 (pywebpush's default) means "deliver now or drop" — if the
            # device isn't currently connected to its push service the message
            # is silently discarded even though the service answers 201. Queue
            # for a few hours instead so alerts arrive when the device wakes up.
            ttl=4 * 60 * 60,
            timeout=10,
        )
        return True
    except WebPushException as exc:
        response = getattr(exc, "response", None)
        status = response.status_code if response is not None else None
        if status in (404, 410):
            logger.info("Pruning dead push subscription %d (HTTP %s)", sub.id, status)
            db.delete(sub)
            db.commit()
            return False
        logger.warning("Push to subscription %d failed (HTTP %s): %s", sub.id, status, exc)
        return False
    except Exception as exc:  # network errors, bad payload, etc.
        logger.warning("Push to subscription %d failed: %s", sub.id, exc)
        return False


def send_to_user(db: Session, user: User, payload: dict) -> int:
    """Send a payload to every subscription belonging to ``user``.

    Returns the number of subscriptions successfully pushed to.
    """
    subs = list(
        db.scalars(select(PushSubscription).where(PushSubscription.user_id == user.id))
    )
    sent = 0
    for sub in subs:
        if send_to_subscription(db, sub, payload):
            sent += 1
    return sent


def send_to_users(db: Session, users: list[User], payload: dict) -> int:
    """Send a payload to all subscriptions of ``users`` (deduplicated by user)."""
    sent = 0
    seen: set[int] = set()
    for user in users:
        if user.id in seen:
            continue
        seen.add(user.id)
        sent += send_to_user(db, user, payload)
    return sent
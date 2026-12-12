"""Outbound email: SMTP send + settings resolution (v1.1.0 password resets).

Settings come from two places, in priority order:

1. The ``email_settings`` row (id=1), editable by admins under
   Settings → Email. The password is Fernet-encrypted at rest with the same
   data-volume key as the HA token (app/ha.py), so a volume backup keeps it
   decryptable and a SECRET_KEY rotation never touches it.
2. The ``SMTP_*`` environment variables (app/config.py), used as fallback.

If neither is configured, :func:`smtp_configured` returns False and the
forgot-password flow tells users to contact an admin instead.

All functions are synchronous; the routes that call them are plain ``def``
endpoints (FastAPI runs those in the worker threadpool).
"""
from __future__ import annotations

import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage

from sqlalchemy.orm import Session

from .config import get_settings
from .ha import decrypt_token, encrypt_token  # same Fernet key as the HA token
from .models import EmailSettings

logger = logging.getLogger("keeper.email")

SMTP_TIMEOUT_SECONDS = 15.0


class EmailError(Exception):
    """Sending email failed, with a message safe to show in the UI."""


@dataclass(frozen=True)
class SmtpSettings:
    host: str
    port: int
    user: str
    password: str
    from_addr: str
    use_tls: bool


def resolve_smtp(db: Session) -> SmtpSettings | None:
    """Effective SMTP settings, or None when email is not configured.

    The DB row wins when it has a non-empty host; otherwise the SMTP_*
    environment variables apply. A stored password that can't be decrypted
    (key file lost/rotated) is treated as empty — the admin must re-enter it.
    """
    row = db.get(EmailSettings, 1)
    if row is not None and (row.host or "").strip():
        password = ""
        if row.password_ciphertext:
            try:
                password = decrypt_token(row.password_ciphertext)
            except Exception:
                logger.warning("email_settings password could not be decrypted")
        return SmtpSettings(
            host=row.host.strip(),
            port=row.port or 587,
            user=(row.user or "").strip(),
            password=password,
            from_addr=(row.from_addr or "").strip(),
            use_tls=bool(row.use_tls),
        )
    settings = get_settings()
    if settings.smtp_host.strip():
        return SmtpSettings(
            host=settings.smtp_host.strip(),
            port=settings.smtp_port,
            user=settings.smtp_user.strip(),
            password=settings.smtp_password,
            from_addr=settings.smtp_from.strip(),
            use_tls=settings.smtp_use_tls,
        )
    return None


def smtp_configured(db: Session) -> bool:
    """True when the forgot-password flow can actually send email."""
    return resolve_smtp(db) is not None


def encrypt_password(plain: str) -> bytes:
    """Fernet-encrypt the SMTP password for storage (see app/ha.py)."""
    return encrypt_token(plain)


def send_mail(
    db: Session, to_addr: str, subject: str, body: str, smtp: SmtpSettings | None = None
) -> None:
    """Send one plain-text email. Raises ``EmailError`` with a UI-safe message.

    ``smtp`` lets the admin settings page test a configuration before it is
    saved; when omitted, the effective stored/env settings are resolved.
    """
    if smtp is None:
        smtp = resolve_smtp(db)
    if smtp is None:
        raise EmailError("Email is not configured on this server.")
    from_addr = smtp.from_addr or smtp.user or "openhusbandry@localhost"
    msg = EmailMessage()
    # Clean display-name form unless the caller already included one.
    if "<" in from_addr:
        msg["From"] = from_addr
    else:
        msg["From"] = f"OpenHusbandry <{from_addr}>"
    # Providers like Gmail/M365 rewrite the sender on outbound mail; an
    # explicit Reply-To keeps the configured address visible to recipients.
    if smtp.from_addr and smtp.user and smtp.from_addr != smtp.user:
        msg["Reply-To"] = from_addr
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg.set_content(body)
    try:
        if smtp.use_tls:
            context = ssl.create_default_context()
            with smtplib.SMTP(smtp.host, smtp.port, timeout=SMTP_TIMEOUT_SECONDS) as srv:
                srv.ehlo()
                srv.starttls(context=context)
                if smtp.user:
                    srv.login(smtp.user, smtp.password)
                srv.send_message(msg, from_addr=from_addr, to_addrs=[to_addr])
        else:
            with smtplib.SMTP(smtp.host, smtp.port, timeout=SMTP_TIMEOUT_SECONDS) as srv:
                if smtp.user:
                    srv.login(smtp.user, smtp.password)
                srv.send_message(msg, from_addr=from_addr, to_addrs=[to_addr])
    except (smtplib.SMTPException, OSError) as exc:
        # Never leak credentials or full server output into the UI.
        raise EmailError(f"Could not send email ({type(exc).__name__}).") from exc


def send_password_reset_email(db: Session, to_addr: str, otp: str) -> None:
    """Send the 6-digit password-reset code."""
    body = (
        "Someone asked to reset the password for your OpenHusbandry account.\n"
        "\n"
        f"Your reset code is: {otp}\n"
        "\n"
        "The code expires in 15 minutes and can be used once.\n"
        "If you didn't request this, you can ignore this email — your\n"
        "password stays unchanged.\n"
    )
    send_mail(db, to_addr, "Your OpenHusbandry reset code", body)
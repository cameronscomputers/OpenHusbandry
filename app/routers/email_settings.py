"""Admin SMTP email settings (v1.1.0 password-reset support).

The ``email_settings`` row (id=1) overrides the ``SMTP_*`` environment
variables; clearing the host in the form falls back to the env again. The
password is Fernet-encrypted at rest with the same data-volume key as the HA
token (app/ha.py). All routes are plain ``def`` endpoints so the blocking
smtplib calls in "Test send" run in the worker threadpool.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..auth import FLASH_COOKIE, flash_redirect, get_flash, require_admin
from ..config import get_settings
from ..database import get_db
from ..email import EmailError, SmtpSettings, encrypt_password, resolve_smtp, send_mail
from ..ha import decrypt_token
from ..models import EmailSettings, User, utcnow

from ..jinja import templates  # shared env — see app/jinja.py

router = APIRouter()


def _form_to_smtp(
    db: Session, host: str, port: str, smtp_user: str, from_addr: str,
    use_tls: bool, password: str,
) -> tuple[SmtpSettings | None, str | None]:
    """Build SmtpSettings from posted form values.

    Returns ``(settings, error)`` — exactly one is None. An empty password
    falls back to the stored ciphertext (so the form can save other fields
    without re-entering the password).
    """
    host = host.strip()
    try:
        port_num = int(port)
    except ValueError:
        return None, "Enter a valid port number (1–65535)."
    if not 1 <= port_num <= 65535:
        return None, "Enter a valid port number (1–65535)."

    stored_password = ""
    row = db.get(EmailSettings, 1)
    if row is not None and row.password_ciphertext:
        try:
            stored_password = decrypt_token(row.password_ciphertext)
        except Exception:
            stored_password = ""
    password = password.strip() or stored_password

    smtp_user = smtp_user.strip()
    if smtp_user and not password:
        return None, "An SMTP username is set — enter its password too."

    return (
        SmtpSettings(
            host=host,
            port=port_num,
            user=smtp_user,
            password=password,
            from_addr=from_addr.strip(),
            use_tls=use_tls,
        ),
        None,
    )


def _render_email_page(
    request: Request,
    db: Session,
    admin: User,
    form: dict | None = None,
    status_code: int = 200,
    notice: str | None = None,
):
    """Render the email settings page.

    ``form`` carries the values posted by a test-email submission so nothing
    the admin typed resets to blank; each field falls back to the saved row
    and then the SMTP_* environment defaults. ``password`` is never echoed
    back into the page — a blank field means "keep the stored password".
    ``notice`` is an inline message for direct re-renders (a redirect would
    lose the unsaved values).
    """
    # A direct notice (from this request) wins over any stale flash cookie,
    # so the message the admin just acted on is what they see.
    flash = notice or get_flash(request)
    row = db.get(EmailSettings, 1)
    settings = get_settings()
    if row is not None and (row.host or "").strip():
        source = "database"
    elif settings.smtp_host.strip():
        source = "environment"
    else:
        source = None
    if form is None:
        values = {
            "host": row.host if row else "",
            "port": str(row.port if row else (settings.smtp_port or 587)),
            "smtp_user": row.user if row else "",
            "from_addr": row.from_addr if row else "",
            "use_tls": bool(row.use_tls) if row else settings.smtp_use_tls,
            "to_addr": admin.email,
        }
    else:
        values = {
            "host": form.get("host", ""),
            "port": form.get("port", "") or str(settings.smtp_port or 587),
            "smtp_user": form.get("smtp_user", ""),
            "from_addr": form.get("from_addr", ""),
            "use_tls": form.get("use_tls") == "on",
            "to_addr": form.get("to_addr", "") or admin.email,
        }
    context = {
        "user": admin,
        "settings": settings,
        "flash": flash,
        "row": row,
        "effective": resolve_smtp(db),
        "source": source,
        "env_configured": bool(settings.smtp_host.strip()),
        "password_saved": bool(row is not None and row.password_ciphertext),
        "form": values,
    }
    response = templates.TemplateResponse(
        request, "settings_email.html", context, status_code=status_code
    )
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


@router.get("/settings/email")
def email_settings_page(
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    return _render_email_page(request, db, admin)


@router.post("/settings/email")
def email_settings_save(
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    host: str = Form(""),
    port: str = Form("587"),
    smtp_user: str = Form(""),
    from_addr: str = Form(""),
    use_tls: str = Form(""),
    password: str = Form(""),
):
    smtp, error = _form_to_smtp(db, host, port, smtp_user, from_addr, use_tls == "on", password)
    if error:
        return flash_redirect("/settings/email", error)

    row = db.get(EmailSettings, 1)
    if row is None:
        row = EmailSettings(id=1, updated_at=utcnow())
        db.add(row)
    row.host = smtp.host or None
    row.port = smtp.port
    row.user = smtp.user or None
    if password.strip():
        row.password_ciphertext = encrypt_password(password.strip())
    elif row.password_ciphertext is None and smtp.user:
        # _form_to_smtp already rejected this; belt-and-braces.
        db.rollback()
        return flash_redirect("/settings/email", "An SMTP username is set — enter its password too.")
    row.from_addr = smtp.from_addr or None
    row.use_tls = smtp.use_tls
    row.updated_at = utcnow()
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect("/settings/email", "Could not save email settings.")
    if smtp.host:
        return flash_redirect("/settings/email", "Email settings saved.")
    return flash_redirect(
        "/settings/email",
        "Email settings saved — host is empty, so the SMTP_* environment variables apply.",
    )


@router.get("/settings/email/clear")
def email_settings_clear(
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Clear the saved SMTP host so the SMTP_* environment variables apply.

    A standalone link (not part of the settings form) so clearing never
    interacts with the other fields the admin may have edited.
    """
    row = db.get(EmailSettings, 1)
    if row is not None:
        row.host = None
        row.updated_at = utcnow()
        db.commit()
    return flash_redirect(
        "/settings/email", "Saved SMTP host cleared — the SMTP_* environment variables apply."
    )


@router.post("/settings/email/test")
def email_settings_test(
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    to_addr: str = Form(""),
    host: str = Form(""),
    port: str = Form("587"),
    smtp_user: str = Form(""),
    from_addr: str = Form(""),
    use_tls: str = Form(""),
    password: str = Form(""),
):
    """Send a test email using the posted form values (unsaved changes OK).

    The page is re-rendered with every submitted value preserved, so testing
    never resets fields the admin filled in. An empty password falls back to
    the stored ciphertext (handled by _form_to_smtp); the password itself is
    never echoed back into the form.
    """
    form = {
        "host": host,
        "port": port,
        "smtp_user": smtp_user,
        "from_addr": from_addr,
        "use_tls": use_tls,
        "to_addr": to_addr,
    }
    to_addr = to_addr.strip()
    if not to_addr:
        return _render_email_page(
            request, db, admin, form, 400,
            notice="Enter an address to send the test email to.",
        )
    smtp, error = _form_to_smtp(db, host, port, smtp_user, from_addr, use_tls == "on", password)
    if error:
        return _render_email_page(request, db, admin, form, 400, notice=error)
    if not smtp.host:
        resolved = resolve_smtp(db)
        if resolved is None:
            return _render_email_page(
                request, db, admin, form, 400,
                notice="Email is not configured — enter an SMTP host or set the SMTP_* variables.",
            )
        smtp = resolved
    try:
        send_mail(
            db,
            to_addr,
            "OpenHusbandry test email",
            "This is a test message from your OpenHusbandry instance.\n"
            "If you received it, password-reset emails will work too.\n",
            smtp=smtp,
        )
    except EmailError as exc:
        return _render_email_page(
            request, db, admin, form, 400, notice=f"Test failed: {exc}"
        )
    except Exception as exc:  # connection refused, DNS, timeout
        return _render_email_page(
            request, db, admin, form, 400,
            notice=f"Test failed: could not reach {smtp.host} ({type(exc).__name__})",
        )
    return _render_email_page(
        request, db, admin, form, notice=f"Test email sent to {to_addr}."
    )
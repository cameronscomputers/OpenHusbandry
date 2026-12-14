"""Auth + account management routes (login, register, /admin/users, /profile)."""
import logging
import secrets
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..auth import (
    FLASH_COOKIE,
    clear_session_cookie,
    flash_redirect,
    get_current_user,
    get_flash,
    hash_password,
    require_admin,
    set_session_cookie,
    sign,
    sign_flash,
    touch_last_login,
    unsign,
    verify_password,
)
from ..config import get_settings
from ..database import get_db
from ..email import EmailError, send_password_reset_email, smtp_configured
from ..ha import HAError, decrypt_token, ha_notify_push, ha_notify_services
from ..models import (
    Enclosure,
    Event,
    FeederItem,
    Feeding,
    HASettings,
    PasswordResetOTP,
    ResourceShare,
    Reptile,
    StockMovement,
    User,
    Weight,
    utcnow,
)

from ..jinja import templates  # shared env — see app/jinja.py

from .reptiles import _remove_photo_file  # photo file cleanup for cascaded deletes
from .schedules import purge_schedules_for

logger = logging.getLogger("keeper.auth")

router = APIRouter()
ROLES = ("admin", "keeper", "viewer")

# In-memory per-IP throttle on login attempts: at most _LOGIN_MAX_ATTEMPTS
# failed logins per _LOGIN_WINDOW_SECONDS before the endpoint returns 429.
# Deliberately simple — no shared store, so it resets on restart; good enough
# to slow down casual brute-forcing of a self-hosted box.
_LOGIN_WINDOW_SECONDS = 300
_LOGIN_MAX_ATTEMPTS = 10
_failed_logins: dict[str, list[float]] = defaultdict(list)


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _login_throttled(request: Request) -> bool:
    ip = _client_ip(request)
    now = time.monotonic()
    _failed_logins[ip] = [t for t in _failed_logins[ip] if now - t < _LOGIN_WINDOW_SECONDS]
    if not _failed_logins[ip]:
        del _failed_logins[ip]
    return len(_failed_logins[ip]) >= _LOGIN_MAX_ATTEMPTS


def _record_failed_login(request: Request) -> None:
    _failed_logins[_client_ip(request)].append(time.monotonic())


def email_exists(db: Session, email: str) -> bool:
    return db.scalar(select(User).where(func.lower(User.email) == email)) is not None


@router.get("/login")
def login_page(request: Request, user: User | None = Depends(get_current_user)):
    if user is not None:
        return RedirectResponse("/", status_code=303)
    # Pick up a flash message (e.g. "Password updated" after a reset).
    flash = get_flash(request)
    response = templates.TemplateResponse(
        request, "login.html", {"settings": get_settings(), "error": None, "flash": flash}
    )
    if flash and request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


@router.post("/login")
def login(
    request: Request,
    db: Session = Depends(get_db),
    email: str = Form(...),
    password: str = Form(...),
):
    # On failure, re-render the form with the submitted email repopulated
    # (password stays blank by design) so the user doesn't retype everything.
    if _login_throttled(request):
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "settings": get_settings(),
                "error": "Too many failed login attempts. Please try again in a few minutes.",
                "email": email,
            },
            status_code=429,
        )
    user = db.scalar(select(User).where(func.lower(User.email) == email.strip()))
    if user is None or not verify_password(user.password_hash, password):
        _record_failed_login(request)
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "settings": get_settings(),
                "error": "Invalid email or password.",
                "email": email,
            },
            status_code=401,
        )
    touch_last_login(db, user)
    redirect = RedirectResponse("/", status_code=303)
    set_session_cookie(redirect, user.id)
    redirect.delete_cookie("flash")
    return redirect


@router.post("/logout")
def logout():
    redirect = RedirectResponse("/login", status_code=303)
    clear_session_cookie(redirect)
    redirect.delete_cookie("flash")
    return redirect


@router.get("/register")
def register_page(
    request: Request, user: User | None = Depends(get_current_user)
):
    if user is not None:
        return RedirectResponse("/", status_code=303)
    if not get_settings().allow_registration:
        return templates.TemplateResponse(
            request,
            "register.html",
            {"settings": get_settings(), "error": "Registration is disabled."},
            status_code=403,
        )
    return templates.TemplateResponse(
        request, "register.html", {"settings": get_settings(), "error": None}
    )


@router.post("/register")
def register(
    request: Request,
    db: Session = Depends(get_db),
    email: str = Form(...),
    display_name: str = Form(""),
    password: str = Form(...),
    password_confirm: str = Form(...),
):
    settings = get_settings()
    if not settings.allow_registration:
        return templates.TemplateResponse(
            request,
            "register.html",
            {"settings": settings, "error": "Registration is disabled."},
            status_code=403,
        )
    email = email.strip()
    if not email or "@" not in email:
        error = "Please enter a valid email address."
    elif len(password) < 8:
        error = "Password must be at least 8 characters."
    elif password != password_confirm:
        error = "Passwords do not match."
    elif email_exists(db, email):
        error = "An account with that email already exists."
    else:
        error = None
    if error:
        return templates.TemplateResponse(
            request,
            "register.html",
            {
                "settings": settings,
                "error": error,
                # Repopulate what the user already typed (passwords stay blank).
                "email": email,
                "display_name": display_name,
            },
            status_code=400,
        )
    user = User(
        email=email,
        password_hash=hash_password(password),
        display_name=display_name.strip() or email.split("@")[0],
        role="keeper",
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return templates.TemplateResponse(
            request,
            "register.html",
            {
                "settings": settings,
                "error": "An account with that email already exists.",
                "email": email,
                "display_name": display_name,
            },
            status_code=400,
        )
    db.refresh(user)
    redirect = RedirectResponse("/", status_code=303)
    set_session_cookie(redirect, user.id)
    redirect.delete_cookie("flash")
    return redirect


# ---------- Forgot password (email OTP) ----------

# Pending-OTP cookie: links the "send me a code" step to the "enter code"
# step without putting anything in the URL. Signed, short-lived (the OTP's
# own TTL), and http-only.
PENDING_RESET_COOKIE = "pwd_reset"
OTP_TTL_MINUTES = 15
OTP_MAX_ATTEMPTS = 5


def _render_forgot(request: Request, db: Session, template_error: str | None = None,
                   email: str = "", step: str | None = None, status_code: int = 200):
    """Shared renderer for both forgot-password steps.

    Picks up any flash message (e.g. the generic "code is on its way" notice
    set by the POST redirect) and clears the flash cookie, matching the
    pattern used by the admin users page.
    """
    flash = get_flash(request)
    context = {
        "settings": get_settings(),
        "error": template_error,
        "flash": flash,
        "step": step,
        "email": email,
        "email_configured": smtp_configured(db),
        "otp_ttl_minutes": OTP_TTL_MINUTES,
    }
    response = templates.TemplateResponse(
        request, "forgot_password.html", context, status_code=status_code
    )
    if flash and request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


def _forgot_page(
    request: Request,
    db: Session,
    error: str | None = None,
    email: str = "",
    status_code: int = 200,
):
    return _render_forgot(request, db, error, email, None, status_code)


def _verify_page(
    request: Request,
    db: Session,
    error: str | None = None,
    status_code: int = 200,
    email: str | None = None,
):
    return _render_forgot(request, db, error, email or "", "verify", status_code)


@router.get("/forgot-password")
def forgot_password_page(request: Request, db: Session = Depends(get_db)):
    return _forgot_page(request, db)


@router.post("/forgot-password")
def forgot_password_request(
    request: Request,
    db: Session = Depends(get_db),
    email: str = Form(...),
):
    email = email.strip()
    # Format problems are the only thing revealed here — they depend solely on
    # the submitted input, not on whether an account exists.
    if not email or "@" not in email:
        return _forgot_page(request, db, "Please enter a valid email address.", email)

    # Enumeration-safe: the response below is identical whether or not the
    # account exists — always advance to the verify step with the same
    # generic flash. The pending cookie is only set when a code could
    # actually be sent; without it the verify step answers with the same
    # generic "invalid or expired" error an unknown email would get.
    response = RedirectResponse("/forgot-password/verify", status_code=303)
    response.set_cookie(
        FLASH_COOKIE,
        sign_flash(
            "If an account exists for that email, a reset code is on its way. "
            f"The code expires in {OTP_TTL_MINUTES} minutes."
        ),
        max_age=60,
        httponly=True,
        samesite="lax",
    )

    user = db.scalar(select(User).where(func.lower(User.email) == email.lower()))
    if user is None or not smtp_configured(db):
        if user is not None:
            logger.warning(
                "password reset requested for %s but email is not configured", user.email
            )
        return response

    # One outstanding code per user: drop any earlier ones first.
    db.execute(
        PasswordResetOTP.__table__.delete().where(PasswordResetOTP.user_id == user.id)
    )
    code = f"{secrets.randbelow(1_000_000):06d}"
    expires_at = (
        datetime.now(timezone.utc) + timedelta(minutes=OTP_TTL_MINUTES)
    ).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    db.add(
        PasswordResetOTP(
            user_id=user.id,
            otp_hash=hash_password(code),
            expires_at=expires_at,
        )
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # The redirect above is returned regardless: internal failures must
        # not become an enumeration signal (only this account's owner would
        # ever notice — they simply won't receive a code).
        logger.exception("could not create reset code for user %s", user.id)
        return response

    # Send outside the transaction: a failed SMTP send must not lose the row
    # (the user can retry via "Send a new one"), and a slow SMTP server must
    # not hold the DB open. Send failures stay in the logs — surfacing them
    # on the page would reveal that the account exists.
    try:
        send_password_reset_email(db, user.email, code)
    except EmailError:
        logger.exception("reset code email failed for user %s", user.id)

    response.set_cookie(
        PENDING_RESET_COOKIE,
        sign({"uid": user.id}),
        max_age=OTP_TTL_MINUTES * 60,
        httponly=True,
        samesite="lax",
    )
    return response


@router.get("/forgot-password/verify")
def forgot_password_verify_page(request: Request, db: Session = Depends(get_db)):
    # Render the verify step unconditionally. Bouncing cookie-less visitors
    # back to step 1 would reveal that no code was issued for the email they
    # just submitted — the verify form must look identical either way.
    return _verify_page(request, db)


@router.post("/forgot-password/verify")
def forgot_password_verify(
    request: Request,
    db: Session = Depends(get_db),
    otp: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
):
    # Only format-level errors are surfaced before the code is checked —
    # they depend on the submitted input alone, not on account state.
    if len(password) < 8:
        return _verify_page(request, db, "New password must be at least 8 characters.", 400)
    if password != password_confirm:
        return _verify_page(request, db, "Passwords do not match.", 400)

    # Enumeration-safe: a missing/expired cookie, a deleted account, or a
    # missing/expired/voided code all produce the same generic error. Never
    # redirect or hint at which of these actually happened.
    invalid_code = _verify_page(
        request, db, "Invalid or expired reset code — request a new one below.", 400
    )
    payload = unsign(request.cookies.get(PENDING_RESET_COOKIE) or "", max_age=OTP_TTL_MINUTES * 60)
    user = db.get(User, payload.get("uid")) if payload else None
    if user is None:
        return invalid_code

    pending = db.scalar(
        select(PasswordResetOTP)
        .where(PasswordResetOTP.user_id == user.id)
        .order_by(PasswordResetOTP.id.desc())
    )
    if pending is None or pending.expires_at < utcnow() or pending.attempts >= OTP_MAX_ATTEMPTS:
        if pending is not None:
            db.delete(pending)
            db.commit()
        return invalid_code

    otp = (otp or "").strip()
    if not otp.isdigit() or len(otp) != 6 or not verify_password(pending.otp_hash, otp):
        pending.attempts += 1
        db.commit()
        remaining = OTP_MAX_ATTEMPTS - pending.attempts
        return _verify_page(
            request,
            db,
            f"Invalid code. {remaining} attempt{'s' if remaining != 1 else ''} left before it's voided.",
            400,
        )

    # Code valid: set the new password, consume the code, end the flow.
    user.password_hash = hash_password(password)
    db.delete(pending)
    db.commit()

    response = flash_redirect(
        "/login", "Password updated — log in with your new password."
    )
    response.delete_cookie(PENDING_RESET_COOKIE)
    return response


# ---------- Admin: user management (admin role only) ----------


@router.get("/admin/users")
def admin_users_page(
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    users = db.scalars(select(User).order_by(User.created_at)).all()
    admin_count = db.scalar(
        select(func.count()).select_from(User).where(User.role == "admin")
    )
    flash = get_flash(request)
    owned_counts = {u.id: _owned_counts(db, u.id) for u in users}
    response = templates.TemplateResponse(
        request,
        "admin_users.html",
        {
            "user": admin,
            "users": users,
            "roles": ROLES,
            "admin_count": admin_count,
            "settings": get_settings(),
            "flash": flash,
            "owned_counts": owned_counts,
        },
    )
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


@router.post("/admin/users")
def admin_create_user(
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    email: str = Form(...),
    display_name: str = Form(""),
    password: str = Form(...),
    role: str = Form("keeper"),
):
    email = email.strip()
    if role not in ROLES:
        role = "keeper"
    if not email or "@" not in email:
        return flash_redirect("/admin/users", "Please enter a valid email address.")
    if len(password) < 8:
        return flash_redirect("/admin/users", "Password must be at least 8 characters.")
    if email_exists(db, email):
        return flash_redirect("/admin/users", "That email is already registered.")
    user = User(
        email=email,
        password_hash=hash_password(password),
        display_name=display_name.strip() or email.split("@")[0],
        role=role,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect("/admin/users", "That email is already registered.")
    return flash_redirect("/admin/users", f"Created {role} account for {email}.")


@router.post("/admin/users/{user_id}/role")
def admin_set_role(
    user_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    role: str = Form("keeper"),
):
    user = db.get(User, user_id)
    if user is None:
        return flash_redirect("/admin/users", "User not found.")
    if role not in ROLES:
        role = "keeper"
    if user.id == admin.id and role != "admin":
        return flash_redirect(
            "/admin/users", "You cannot demote your own admin account."
        )
    user.role = role
    db.commit()
    return flash_redirect("/admin/users", f"{user.email} is now {role}.")


@router.post("/admin/users/{user_id}/reset-password")
def admin_reset_password(
    user_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    password: str = Form(...),
):
    user = db.get(User, user_id)
    if user is None:
        return flash_redirect("/admin/users", "User not found.")
    if len(password) < 8:
        return flash_redirect("/admin/users", "Password must be at least 8 characters.")
    user.password_hash = hash_password(password)
    db.commit()
    return flash_redirect("/admin/users", f"Password reset for {user.email}.")


@router.post("/admin/users/{user_id}/email")
def admin_set_email(
    user_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    email: str = Form(...),
):
    user = db.get(User, user_id)
    if user is None:
        return flash_redirect("/admin/users", "User not found.")
    email = email.strip()
    if not email or "@" not in email:
        return flash_redirect("/admin/users", "Please enter a valid email address.")
    if email.lower() != user.email.lower():
        if email_exists(db, email):
            return flash_redirect("/admin/users", "That email is already registered.")
        user.email = email
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return flash_redirect("/admin/users", "That email is already registered.")
    return flash_redirect("/admin/users", f"Email updated for {email}.")


def _owned_counts(db: Session, user_id: int) -> dict:
    """Count the reptiles/enclosures/feeder items a user owns (delete-form UI)."""
    return {
        "reptiles": db.query(Reptile).filter(Reptile.owner_id == user_id).count(),
        "enclosures": db.query(Enclosure).filter(Enclosure.owner_id == user_id).count(),
        "feeder_items": db.query(FeederItem).filter(FeederItem.owner_id == user_id).count(),
    }


def _transfer_user_owned(db: Session, user: User, target: User):
    """Move everything ``user`` owns to ``target`` (mirrors reptile_transfer).

    Returns the target's display name for the flash message. Reptiles in an
    enclosure the target cannot access are unhoused, exactly like the
    per-reptile transfer flow.
    """
    target_name = target.display_name or target.email
    db.query(Enclosure).filter(Enclosure.owner_id == user.id).update(
        {Enclosure.owner_id: target.id}, synchronize_session=False
    )
    db.query(FeederItem).filter(FeederItem.owner_id == user.id).update(
        {FeederItem.owner_id: target.id}, synchronize_session=False
    )
    for reptile in db.query(Reptile).filter(Reptile.owner_id == user.id).all():
        enclosure_id = reptile.enclosure_id
        if enclosure_id is not None and target.role != "admin":
            enclosure = db.get(Enclosure, enclosure_id)
            has_access = enclosure is not None and (
                enclosure.owner_id == target.id
                or db.scalar(
                    select(ResourceShare.id).where(
                        ResourceShare.resource_type == "enclosure",
                        ResourceShare.resource_id == enclosure.id,
                        ResourceShare.shared_with_user_id == target.id,
                    )
                )
                is not None
            )
            if not has_access:
                enclosure_id = None
        reptile.enclosure_id = enclosure_id
        reptile.owner_id = target.id
        db.add(
            Event(
                reptile_id=reptile.id,
                event_type="transfer",
                notes=f"Ownership transferred to {target_name} on account deletion.",
                user_id=None,
            )
        )
    return target_name


def _delete_user_owned(db: Session, user_id: int) -> list[str]:
    """Delete everything ``user_id`` owns; SQLite cascades the dependents.

    Returns the photo filenames of the owned reptiles so the caller can remove
    the files after committing — the bulk row deletes below bypass the photo
    cleanup that the single-reptile delete route performs.
    """
    photos = [
        p
        for (p,) in db.execute(
            select(Reptile.photo_path).where(
                Reptile.owner_id == user_id, Reptile.photo_path.isnot(None)
            )
        )
    ]
    # Polymorphic schedule targets have no FK: purge schedules for the owned
    # reptiles/enclosures before the bulk deletes take those rows away.
    reptile_ids = list(db.scalars(select(Reptile.id).where(Reptile.owner_id == user_id)))
    enclosure_ids = list(
        db.scalars(select(Enclosure.id).where(Enclosure.owner_id == user_id))
    )
    purge_schedules_for(db, "reptile", reptile_ids)
    purge_schedules_for(db, "enclosure", enclosure_ids)
    db.query(Reptile).filter(Reptile.owner_id == user_id).delete(synchronize_session=False)
    db.query(Enclosure).filter(Enclosure.owner_id == user_id).delete(synchronize_session=False)
    db.query(FeederItem).filter(FeederItem.owner_id == user_id).delete(synchronize_session=False)
    return photos


@router.post("/admin/users/{user_id}/delete")
def admin_delete_user(
    user_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    owned_action: str = Form(""),
    transfer_to: int | None = Form(None),
):
    """Delete a user account.

    Owned reptiles/enclosures/feeder items must be handled explicitly:
    ``owned_action=transfer`` (with ``transfer_to``) moves them to another
    keeper/admin; ``owned_action=delete`` removes them with the account.
    Activity records (feedings, weights, events, stock movements) keep
    existing and just lose their user link.
    """
    user = db.get(User, user_id)
    if user is None:
        return flash_redirect("/admin/users", "User not found.")
    if user.id == admin.id:
        return flash_redirect("/admin/users", "You cannot delete your own account.")
    admin_count = db.scalar(
        select(func.count()).select_from(User).where(User.role == "admin")
    )
    if user.role == "admin" and admin_count <= 1:
        return flash_redirect(
            "/admin/users", "You cannot delete the last remaining admin."
        )

    counts = _owned_counts(db, user.id)
    has_owned = any(counts.values())
    if has_owned and owned_action not in ("transfer", "delete"):
        return flash_redirect(
            "/admin/users",
            "This user owns reptiles, enclosures and/or feeder items — "
            "choose whether to transfer them or delete them.",
        )

    target = None
    if owned_action == "transfer":
        target = db.get(User, transfer_to) if transfer_to else None
        if target is None or target.id == user.id or target.role not in ("keeper", "admin"):
            return flash_redirect(
                "/admin/users", "Transfer needs another keeper or admin account."
            )
        # Per-owner name uniqueness on reptiles: bail before writing anything
        # if the target already has a same-named reptile.
        for reptile in db.query(Reptile).filter(Reptile.owner_id == user.id).all():
            clash = db.scalar(
                select(Reptile.id)
                .where(
                    Reptile.owner_id == target.id,
                    Reptile.name == reptile.name,
                    Reptile.id != reptile.id,
                )
                .limit(1)
            )
            if clash:
                return flash_redirect(
                    "/admin/users",
                    f"{target.display_name or target.email} already owns a reptile "
                    f"named {reptile.name} — rename or delete that one first.",
                )

    orphan_photos: list[str] = []
    if owned_action == "transfer":
        target_name = _transfer_user_owned(db, user, target)
    elif owned_action == "delete":
        orphan_photos = _delete_user_owned(db, user.id)

    # History tables (feedings, weights, events, stock movements) reference
    # users.id with no ON DELETE action, so keep the rows and drop the link.
    for model in (Feeding, StockMovement, Weight, Event):
        db.execute(model.__table__.update().where(model.user_id == user.id).values(user_id=None))
    email = user.email
    db.delete(user)
    db.commit()
    # Photo files of the deleted reptiles — best-effort, after the commit so a
    # failed delete never strands files whose rows still exist.
    for photo in orphan_photos:
        _remove_photo_file(photo)
    if owned_action == "transfer":
        return flash_redirect(
            "/admin/users",
            f"Deleted account {email}; owned items transferred to {target_name}.",
        )
    if owned_action == "delete" and has_owned:
        return flash_redirect(
            "/admin/users", f"Deleted account {email} and the items it owned."
        )
    return flash_redirect("/admin/users", f"Deleted account {email}.")


# ---------- Profile ----------


def _ha_notify_context(db: Session) -> dict:
    """HA notify dropdown data for the profile page.

    Calls HA only when the global HA row (id=1) has a base URL and stored
    token. Page loads normally must never call HA — this dropdown is the one
    accepted exception (guarded so the page still renders when HA is
    unreachable; the free-text input is the fallback either way).
    """
    ctx = {
        "ha_connected": False,
        "notify_services": [],
        "global_notify_service": None,
        "ha_error": None,
    }
    ha = db.get(HASettings, 1)
    if ha is None or not ha.base_url:
        return ctx
    ctx["global_notify_service"] = ha.notify_service
    try:
        token = decrypt_token(ha.token_ciphertext)
    except Exception:
        ctx["ha_error"] = "The stored HA token can't be decrypted — check Settings → Home Assistant."
        return ctx
    ctx["ha_connected"] = True
    try:
        ctx["notify_services"] = ha_notify_services(ha.base_url, token)
    except HAError as exc:
        ctx["ha_error"] = str(exc)
    except Exception as exc:  # connection refused, DNS, timeout
        ctx["ha_error"] = f"Could not reach Home Assistant ({type(exc).__name__})."
    return ctx


@router.get("/profile")
def profile_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    flash = get_flash(request)
    response = templates.TemplateResponse(
        request,
        "profile.html",
        {
            "user": user,
            "settings": get_settings(),
            "flash": flash,
            "error": None,
            **_ha_notify_context(db),
        },
    )
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


@router.post("/profile")
def profile_update(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
    display_name: str = Form(...),
    email: str = Form(""),
    ha_notify_service: str = Form(""),
    theme: str | None = Form(None),
    current_password: str = Form(""),
    new_password: str = Form(""),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    display_name = display_name.strip()
    email = email.strip()
    if not display_name:
        return _profile_render(request, user, db, "Display name cannot be empty.", email)
    if not email or "@" not in email:
        return _profile_render(
            request, user, db, "Please enter a valid email address.", email
        )
    if email.lower() != user.email.lower() and email_exists(db, email):
        return _profile_render(
            request, user, db, "An account with that email already exists.", email
        )
    if new_password:
        if len(new_password) < 8:
            return _profile_render(
                request, user, db, "New password must be at least 8 characters.", email
            )
        if not verify_password(user.password_hash, current_password):
            return _profile_render(
                request, user, db, "Current password is incorrect.", email
            )
        user.password_hash = hash_password(new_password)
        message = "Password updated."
    else:
        message = "Profile updated."
    user.display_name = display_name
    if email.lower() != user.email.lower():
        user.email = email
        message = "Profile updated — your login email has changed."
    service = ha_notify_service.strip()
    user.ha_notify_service = service if service else None
    # Theme is only touched when the form actually carries it (the other
    # /profile forms post without it); closed set, unexpected → 'system'
    # (no DB-level CHECK: SQLite can't add one cheaply).
    if theme is not None:
        user.theme = theme if theme in ("light", "dark", "system") else "system"
    try:
        db.commit()
    except IntegrityError:
        # Lost a race against a concurrent signup for the same email.
        db.rollback()
        return _profile_render(
            request, user, db, "An account with that email already exists.", email
        )
    return flash_redirect("/profile", message)


@router.post("/profile/ha-test")
def profile_ha_test(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    """Send a test push to the user's own notify service (or the global one)."""
    if user is None:
        return RedirectResponse("/login", status_code=303)
    ha = db.get(HASettings, 1)
    if ha is None or not ha.base_url:
        return flash_redirect(
            "/profile",
            "No Home Assistant connection is configured. An admin must set it up under Settings → Home Assistant.",
        )
    service = (user.ha_notify_service or ha.notify_service or "").strip()
    if not service:
        return flash_redirect(
            "/profile", "Set a notify service above first, then test it."
        )
    try:
        token = decrypt_token(ha.token_ciphertext)
    except Exception:
        return flash_redirect(
            "/profile", "The stored HA token can't be decrypted — an admin must re-enter it."
        )
    try:
        ha_notify_push(
            ha.base_url,
            token,
            service,
            "OpenHusbandry",
            "Test notification from your profile page.",
            tag=f"keeper-test:user:{user.id}",
        )
    except HAError as exc:
        return flash_redirect("/profile", f"Test failed: {exc}")
    except Exception as exc:  # connection refused, DNS, timeout
        return flash_redirect(
            "/profile", f"Test failed: could not reach {ha.base_url} ({type(exc).__name__})"
        )
    return flash_redirect("/profile", f"Test notification sent via {service}.")


def _profile_render(request: Request, user: User, db: Session, error: str, email: str = ""):
    return templates.TemplateResponse(
        request,
        "profile.html",
        {
            "user": user,
            "settings": get_settings(),
            "flash": None,
            "error": error,
            "email_value": email or user.email,
            **_ha_notify_context(db),
        },
        status_code=400,
    )

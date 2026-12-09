"""Auth + account management routes (login, register, /admin/users, /profile)."""
import time
from collections import defaultdict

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
    touch_last_login,
    verify_password,
)
from ..config import get_settings
from ..database import get_db
from ..ha import HAError, decrypt_token, ha_notify_push, ha_notify_services
from ..models import Event, Feeding, HASettings, StockMovement, User, Weight

from ..jinja import templates  # shared env — see app/jinja.py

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
    return templates.TemplateResponse(
        request, "login.html", {"settings": get_settings(), "error": None}
    )


@router.post("/login")
def login(
    request: Request,
    db: Session = Depends(get_db),
    email: str = Form(...),
    password: str = Form(...),
):
    if _login_throttled(request):
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "settings": get_settings(),
                "error": "Too many failed login attempts. Please try again in a few minutes.",
            },
            status_code=429,
        )
    user = db.scalar(select(User).where(func.lower(User.email) == email.strip()))
    if user is None or not verify_password(user.password_hash, password):
        _record_failed_login(request)
        return templates.TemplateResponse(
            request,
            "login.html",
            {"settings": get_settings(), "error": "Invalid email or password."},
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
            {"settings": settings, "error": error},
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
            {"settings": settings, "error": "An account with that email already exists."},
            status_code=400,
        )
    db.refresh(user)
    redirect = RedirectResponse("/", status_code=303)
    set_session_cookie(redirect, user.id)
    redirect.delete_cookie("flash")
    return redirect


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


@router.post("/admin/users/{user_id}/delete")
def admin_delete_user(
    user_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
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
    # History tables (feedings, weights, events, stock movements) reference
    # users.id with no ON DELETE action, so keep the rows and drop the link;
    # everything else is ON DELETE SET NULL / CASCADE and handled by SQLite.
    for model in (Feeding, StockMovement, Weight, Event):
        db.execute(model.__table__.update().where(model.user_id == user.id).values(user_id=None))
    email = user.email
    db.delete(user)
    db.commit()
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
    ha_notify_service: str = Form(""),
    current_password: str = Form(""),
    new_password: str = Form(""),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    display_name = display_name.strip()
    if not display_name:
        return _profile_render(request, user, db, "Display name cannot be empty.")
    if new_password:
        if len(new_password) < 8:
            return _profile_render(
                request, user, db, "New password must be at least 8 characters."
            )
        if not verify_password(user.password_hash, current_password):
            return _profile_render(request, user, db, "Current password is incorrect.")
        user.password_hash = hash_password(new_password)
        message = "Password updated."
    else:
        message = "Profile updated."
    user.display_name = display_name
    service = ha_notify_service.strip()
    user.ha_notify_service = service if service else None
    db.commit()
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
            "Reptile Keeper",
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


def _profile_render(request: Request, user: User, db: Session, error: str):
    return templates.TemplateResponse(
        request,
        "profile.html",
        {
            "user": user,
            "settings": get_settings(),
            "flash": None,
            "error": error,
            **_ha_notify_context(db),
        },
        status_code=400,
    )

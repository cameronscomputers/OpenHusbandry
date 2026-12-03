"""Auth + account management routes (login, register, /admin/users, /profile)."""
import time
from collections import defaultdict

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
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
from ..models import User

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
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
    flash = get_flash(request)
    response = templates.TemplateResponse(
        request,
        "admin_users.html",
        {
            "user": admin,
            "users": users,
            "roles": ROLES,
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


# ---------- Profile ----------


@router.get("/profile")
def profile_page(
    request: Request,
    user: User | None = Depends(get_current_user),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    flash = get_flash(request)
    response = templates.TemplateResponse(
        request,
        "profile.html",
        {"user": user, "settings": get_settings(), "flash": flash, "error": None},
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
    current_password: str = Form(""),
    new_password: str = Form(""),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    display_name = display_name.strip()
    if not display_name:
        return _profile_render(request, user, "Display name cannot be empty.")
    if new_password:
        if len(new_password) < 8:
            return _profile_render(
                request, user, "New password must be at least 8 characters."
            )
        if not verify_password(user.password_hash, current_password):
            return _profile_render(request, user, "Current password is incorrect.")
        user.password_hash = hash_password(new_password)
        message = "Password updated."
    else:
        message = "Profile updated."
    user.display_name = display_name
    db.commit()
    return flash_redirect("/profile", message)


def _profile_render(request: Request, user: User, error: str):
    return templates.TemplateResponse(
        request,
        "profile.html",
        {"user": user, "settings": get_settings(), "flash": None, "error": error},
        status_code=400,
    )

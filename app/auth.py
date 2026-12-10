"""Authentication: argon2id password hashing + signed session cookies.

Sessions are an itsdangerous-signed cookie (no server-side session store):
the payload is the user id, so the DB stays the single source of truth.
"""
from fastapi import Depends, Request, Response
from fastapi.responses import RedirectResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error

from .config import get_settings
from .database import get_db, SessionLocal
from .models import User, utcnow

COOKIE_NAME = "session"
FLASH_COOKIE = "flash"
ALL_KEEPERS_COOKIE = "all_keepers"
SESSION_MAX_AGE = 60 * 60 * 24 * 14  # 14 days

# Single source of the exact message shown when a viewer hits a write path
# directly (bypassing the hidden UI controls).
VIEWER_READONLY = "Viewers have read-only access and cannot create or modify records"

_hasher = PasswordHasher()  # argon2id defaults


class Redirect(Exception):
    """Raise from a dependency to bounce to another page (303 See Other).

    FastAPI dependencies cannot return Response objects, and a
    RedirectResponse is not an exception — this is handled by a registered
    exception handler in app.main (see _redirect_handler). An optional
    flash message is carried through to the bounce response.
    """

    def __init__(self, url: str, flash: str | None = None):
        self.url = url
        self.flash = flash
        super().__init__(url)


def sign(value: dict) -> str:
    return URLSafeTimedSerializer(get_settings().secret_key, salt="session").dumps(value)


def unsign(value: str, max_age: int | None = SESSION_MAX_AGE) -> dict | None:
    try:
        return URLSafeTimedSerializer(get_settings().secret_key, salt="session").loads(
            value, max_age=max_age
        )
    except BadSignature:
        return None


def sign_flash(message: str) -> str:
    return URLSafeTimedSerializer(get_settings().secret_key, salt="flash").dumps(message)


def unsign_flash(value: str, max_age: int = 300) -> str | None:
    try:
        message = URLSafeTimedSerializer(
            get_settings().secret_key, salt="flash"
        ).loads(value, max_age=max_age)
    except BadSignature:
        return None
    return message if isinstance(message, str) else None


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except Argon2Error:
        return False


def get_user(db: Session, user_id: int) -> User | None:
    return db.get(User, user_id)


def set_session_cookie(response: RedirectResponse, user_id: int) -> None:
    response.set_cookie(
        COOKIE_NAME,
        sign({"uid": user_id}),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
    )


def clear_session_cookie(response: RedirectResponse) -> None:
    response.delete_cookie(COOKIE_NAME)


def flash_redirect(path: str, message: str) -> RedirectResponse:
    response = RedirectResponse(path, status_code=303)
    response.set_cookie(FLASH_COOKIE, sign_flash(message), max_age=60, httponly=True, samesite="lax")
    return response


def get_current_user(
    request: Request, db: Session = Depends(get_db)
) -> User | None:
    cookie = request.cookies.get(COOKIE_NAME)
    if not cookie:
        return None
    payload = unsign(cookie)
    if payload is None:
        return None
    return get_user(db, payload["uid"])


def get_all_keepers(request: Request) -> bool:
    """Admin-only "All Keepers" scope flag, persisted in a cookie.

    Stored server-side (cookie) rather than in the URL so the toggle
    survives filter clicks and navigation between pages. Only meaningful
    for admins — the scoping helpers re-check ``user.role`` before
    honouring it, so a stray cookie on a non-admin account is inert.
    """
    return request.cookies.get(ALL_KEEPERS_COOKIE) == "1"


def require_admin(user: User | None = Depends(get_current_user)) -> User:
    if user is None:
        raise Redirect("/login")
    if user.role != "admin":
        # authenticated but not an admin — bounce to the dashboard
        raise Redirect("/")
    return user


def require_writer(user: User | None = Depends(get_current_user)) -> User:
    """admin and keeper may write; viewer is read-only (bounced with a flash)."""
    if user is None:
        raise Redirect("/login")
    if user.role == "viewer":
        # authenticated but read-only — bounce to the dashboard explaining why
        raise Redirect("/", flash=VIEWER_READONLY)
    return user


def get_flash(request: Request) -> str | None:
    """Read the one-shot flash message cookie, if present (does not clear it)."""
    value = request.cookies.get(FLASH_COOKIE)
    return unsign_flash(value) if value else None


def touch_last_login(db: Session, user: User) -> None:
    user.last_login_at = utcnow()
    db.commit()


def bootstrap_admin(db: Session) -> User | None:
    """Create the first admin from ADMIN_EMAIL/ADMIN_PASSWORD when the DB is empty."""
    settings = get_settings()
    count = db.scalar(select(func.count()).select_from(User))
    if count:
        return None
    if not settings.admin_email or not settings.admin_password:
        return None
    admin = User(
        email=settings.admin_email,
        password_hash=hash_password(settings.admin_password),
        display_name="Admin",
        role="admin",
    )
    db.add(admin)
    db.commit()
    db.refresh(admin)
    return admin


def bootstrap_admin_session() -> User | None:
    """Run bootstrap in a standalone session (called from app startup)."""
    db = SessionLocal()
    try:
        return bootstrap_admin(db)
    finally:
        db.close()

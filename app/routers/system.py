"""Admin Settings → System page (merged in v1.2.2).

The System tab merges what used to be three separate admin pages — Updates
(``/settings``), Backups (``/settings/backup``) and Email (``/settings/email``)
— into one page with anchor sections (``#backup``, ``#email``). The POST
endpoints keep their original paths (``/settings/email``, ``/settings/email/test``,
``/settings/backup/download``, ``/settings/backup/restore`` …); only the GET
pages moved, and the legacy GETs now 303 here with the matching anchor.

This module owns the page route and the shared context builder so the email
router can re-render the *whole* page (preserving typed SMTP values) when a
test-email submission fails validation. Import direction stays acyclic:
``system`` → ``updates`` (check helpers) + ``backup`` (size helper), and
``email_settings`` → ``system``; ``updates`` itself stays page-free.
"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import FLASH_COOKIE, get_flash, require_admin
from ..config import APP_VERSION, get_settings
from ..database import get_db
from ..email import resolve_smtp
from ..models import EmailSettings, Reptile, User

from ..jinja import templates  # shared env — see app/jinja.py

from . import updates as updates_router
from .backup import _human

router = APIRouter()


def backup_state(db) -> dict:
    """Current database + photo sizes for the Backups card."""
    settings = get_settings()
    db_path = settings.data_dir / "keeper.db"
    photos = settings.photos_dir
    photos_files = (
        sorted(p for p in photos.rglob("*") if p.is_file()) if photos.is_dir() else []
    )
    db_bytes = db_path.stat().st_size if db_path.exists() else 0
    photo_bytes = sum(p.stat().st_size for p in photos_files)
    # Photo files no live reptile references — leftovers whose reptile row (or
    # photo link) is gone; the Backups card offers to remove them.
    referenced = {
        p
        for (p,) in db.execute(
            select(Reptile.photo_path).where(Reptile.photo_path.isnot(None))
        )
    }
    orphan_files = [p for p in photos_files if p.name not in referenced]
    orphan_bytes = sum(p.stat().st_size for p in orphan_files)
    # Free pages SQLite keeps after DELETEs (the file never shrinks on its
    # own) — shown as "reclaimable" so admins know when compaction helps.
    free_bytes = 0
    if db_path.exists():
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                (freelist,) = conn.execute("PRAGMA freelist_count").fetchone()
                (page_size,) = conn.execute("PRAGMA page_size").fetchone()
                free_bytes = freelist * (page_size or 0)
            finally:
                conn.close()
        except sqlite3.Error:
            pass
    return {
        "db_bytes": db_bytes,
        "db_human": _human(db_bytes),
        "free_bytes": free_bytes,
        "free_human": _human(free_bytes),
        "photo_count": len(photos_files),
        "photo_bytes": _human(photo_bytes),
        "orphan_count": len(orphan_files),
        "orphan_bytes": _human(orphan_bytes),
    }


def email_state(db) -> dict:
    """Configured/source banner state for the Email card."""
    row = db.get(EmailSettings, 1)
    settings = get_settings()
    if row is not None and (row.host or "").strip():
        source = "database"
    elif settings.smtp_host.strip():
        source = "environment"
    else:
        source = None
    return {
        "row": row,
        "effective": resolve_smtp(db),
        "source": source,
        "env_configured": bool(settings.smtp_host.strip()),
        "password_saved": bool(row is not None and row.password_ciphertext),
    }


def email_form_values(db, admin: User, form: dict | None = None) -> dict:
    """SMTP form values — saved row defaults, or the posted values on re-render.

    ``password`` is never echoed back; a blank field means "keep the stored
    password".
    """
    row = db.get(EmailSettings, 1)
    settings = get_settings()
    if form is None:
        return {
            "host": row.host if row else "",
            "port": str(row.port if row else (settings.smtp_port or 587)),
            "smtp_user": row.user if row else "",
            "from_addr": row.from_addr if row else "",
            "use_tls": bool(row.use_tls) if row else settings.smtp_use_tls,
            "to_addr": admin.email,
        }
    return {
        "host": form.get("host", ""),
        "port": form.get("port", "") or str(settings.smtp_port or 587),
        "smtp_user": form.get("smtp_user", ""),
        "from_addr": form.get("from_addr", ""),
        "use_tls": form.get("use_tls") == "on",
        "to_addr": form.get("to_addr", "") or admin.email,
    }


def build_system_context(db, user: User, *, email_form: dict | None = None) -> dict:
    """Full context for settings_system.html (updates + backups + email)."""
    settings = get_settings()
    check = updates_router._cached_check()
    latest = check["result"]
    update_available = False
    if latest and latest.get("tag"):
        latest_ver = updates_router._parse_version(latest["tag"])
        current_ver = updates_router._parse_version(APP_VERSION)
        update_available = bool(
            latest_ver and current_ver and latest_ver > current_ver
        )
    context = {
        "user": user,
        "settings": settings,
        "app_version": APP_VERSION,
        # Updates card
        "latest": latest,
        "check_error": check["error"],
        "checked_at": (
            check["checked_at"].isoformat() if check["checked_at"] else None
        ),
        "update_available": update_available,
        "update_requested": updates_router._update_requested_path(settings).exists(),
        "auto_update": updates_router._read_auto_update(settings),
        # Backups card
        **backup_state(db),
        # Email card
        **email_state(db),
        "form": email_form_values(db, user, email_form),
    }
    return context


def render_system_page(
    request: Request,
    db,
    user: User,
    *,
    email_form: dict | None = None,
    email_notice: str | None = None,
    status_code: int = 200,
):
    """Render settings_system.html and clear the flash cookie if present."""
    context = build_system_context(db, user, email_form=email_form)
    # A direct notice (from this request) wins over any stale flash cookie,
    # so the message the admin just acted on is what they see.
    context["flash"] = email_notice or get_flash(request)
    response = templates.TemplateResponse(
        request, "settings_system.html", context, status_code=status_code
    )
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


@router.get("/settings")
def settings_page(request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin)):
    """Admin Settings → System page: version/update card, backups, email."""
    return render_system_page(request, db, user)
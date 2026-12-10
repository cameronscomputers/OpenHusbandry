"""Husbandry.Pro CSV import/export endpoints (admin and keeper).

Imports create records owned by the importing user; exports are scoped to
what the viewer may see (their own + shared rows, or everything for an
admin with All Keepers on).

GET  /settings/import          — upload form (feeders / animals / activity CSVs)
POST /settings/import          — dry-run preview: parse + stats, stash the
                                  uploaded bytes in a private OS temp dir keyed
                                  by a random token (never in /data)
POST /settings/import/confirm  — commit the stashed files, clean up, flash
GET  /settings/import/template — download an import template (header + sample
                                   row) for the chosen service and data type
GET  /settings/import/export   — scoped CSV or ZIP export of what the viewer
                                   may see (owner + shares, or everything for
                                   an admin with All Keepers on)

The preview page posts the token back on confirm, so the files travel with the
decision instead of being re-uploaded.
"""
import shutil
import tempfile
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import Response

from ..auth import FLASH_COOKIE, flash_redirect, get_all_keepers, get_flash, require_writer
from ..config import get_settings
from ..database import get_db
from ..models import User
from ..services import csv_export
from ..services.husbandry_import import commit, preview

from ..jinja import templates  # shared env — see app/jinja.py

router = APIRouter()
STASH_BASE = Path(tempfile.gettempdir()) / "keeper-imports"
FILE_FIELDS = (("feeders", "feeders.csv"), ("animals", "animals.csv"), ("activity", "activity.csv"))


def _clean_stash() -> None:
    """Drop stale preview dirs (any left behind if a user never confirmed)."""
    if not STASH_BASE.is_dir():
        return
    for d in STASH_BASE.iterdir():
        if d.is_dir() and d.stat().st_mtime < __import__("time").time() - 3600:
            shutil.rmtree(d, ignore_errors=True)


def _save_uploads(token: str, files: dict) -> bool:
    """Write uploaded files into the token dir; True when at least one saved."""
    d = STASH_BASE / token
    d.mkdir(parents=True, mode=0o700)
    saved = False
    for field, fname in FILE_FIELDS:
        f = files.get(field)
        if f is None or not (f.filename or "").lower().endswith(".csv"):
            continue
        (d / fname).write_bytes(f.file.read())
        saved = True
    return saved


def _read_stashed(token: str) -> tuple[str, str, str] | None:
    """(feeders, animals, activity) file texts, or None if the token is gone."""
    try:
        uuid.UUID(hex=token)  # token shape check — no path traversal
    except ValueError:
        return None
    d = STASH_BASE / token
    if not d.is_dir():
        return None
    return tuple((d / fname).read_text(encoding="utf-8-sig") if (d / fname).is_file() else "" for _, fname in FILE_FIELDS)


@router.get("/settings/import")
def import_page(request: Request, user: User = Depends(require_writer)):
    flash = get_flash(request)
    response = templates.TemplateResponse(
        request,
        "settings_import.html",
        {"user": user, "settings": get_settings(), "flash": flash, "preview": None},
    )
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


@router.get("/settings/import/template")
def download_template(
    user: User = Depends(require_writer),
    service: str = Query("husbandry_pro", pattern="^(husbandry_pro|generic)$"),
    data_type: str = Query("reptile", pattern="^(reptile|feeder|activity)$"),
):
    """Downloadable import template: header row + one sample row as CSV."""
    csv_text = csv_export.build_template_csv(service, data_type)
    return Response(
        csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{service}-{data_type}-template.csv"'},
    )


@router.get("/settings/import/export")
def export_data(
    user: User = Depends(require_writer),
    db=Depends(get_db),
    data_type: str = Query("all", pattern="^(reptile|feeder|activity|all)$"),
    fmt: str = Query("csv", pattern="^(csv|zip)$"),
    all_keepers: bool = Depends(get_all_keepers),
):
    """Scoped CSV (or ZIP bundle) export of what the viewer may see."""
    content, filename, media_type = csv_export.export_scoped_csv(db, user, data_type, fmt, all_keepers)
    body = content.encode("utf-8") if isinstance(content, str) else content
    return Response(
        body,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/settings/import")
def import_preview(
    request: Request,
    user: User = Depends(require_writer),
    db=Depends(get_db),
    feeders: UploadFile | None = File(None),
    animals: UploadFile | None = File(None),
    activity: UploadFile | None = File(None),
):
    _clean_stash()
    token = uuid.uuid4().hex
    if not _save_uploads(token, {"feeders": feeders, "animals": animals, "activity": activity}):
        shutil.rmtree(STASH_BASE / token, ignore_errors=True)
        return flash_redirect("/settings/import", "Upload at least one CSV file (.csv) to preview.")
    stats = preview(db, *_read_stashed(token))
    response = templates.TemplateResponse(
        request,
        "settings_import.html",
        {"user": user, "settings": get_settings(), "flash": None, "preview": {"token": token, **stats}},
    )
    return response


@router.post("/settings/import/confirm")
def import_confirm(
    user: User = Depends(require_writer),
    db=Depends(get_db),
    token: str = Form(""),
):
    stashed = _read_stashed(token)
    if stashed is None:
        return flash_redirect("/settings/import", "That preview expired — upload the files and preview again.")
    try:
        stats = commit(db, stashed[0], stashed[1], stashed[2], user.id)
    except Exception as e:
        db.rollback()
        return flash_redirect("/settings/import", f"Import failed — nothing was written: {e}")
    finally:
        shutil.rmtree(STASH_BASE / token, ignore_errors=True)
    message = (
        f"Imported {stats['items']} feeder item(s), {stats['sizes']} size(s), "
        f"{stats['animals']} animal(s) and {stats['activity']} activity row(s) "
        f"({stats['skipped']} skipped as existing)."
    )
    warnings = stats["warnings"][:3]
    if warnings:
        message += " " + " ".join(warnings)
    return flash_redirect("/settings/import", message)

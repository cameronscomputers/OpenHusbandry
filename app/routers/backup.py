"""Backup endpoints (admin only).

A backup is a consistent point-in-time snapshot of the SQLite database
produced with ``VACUUM INTO`` — WAL-safe: it takes a read transaction and
writes a clean copy while the live database stays fully writable, so the
app is never locked and nothing under ``/data`` is modified. The optional
``.zip`` bundle additionally includes the ``photos/`` directory and the Home
Assistant Fernet key (``ha_encryption.key``) when present, so a single file is
a complete copy of all app state (``keeper.db`` + ``photos/`` + HA key).

Snapshot/zip building is filesystem-bound, so it runs in the threadpool to
keep the event loop free. Temp files live in the OS temp dir (never in
``/data``) and are removed after the download streams.
"""
import os
import sqlite3
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from ..auth import FLASH_COOKIE, get_flash, require_admin
from ..config import get_settings
from ..ha import KEY_FILENAME
from ..models import User

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")


def _db_path(settings) -> Path:
    return settings.data_dir / "keeper.db"


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _vacuum_into(dest: Path) -> None:
    """Write a consistent snapshot of the live DB to ``dest`` via VACUUM INTO.

    Safe under WAL: SQLite takes a read transaction and writes a clean,
    self-contained copy. The destination is a fresh temp path we control, so
    it is quoted directly (single quotes doubled for safety).
    """
    settings = get_settings()
    conn = sqlite3.connect(str(_db_path(settings)))
    try:
        conn.execute(f"VACUUM INTO '{str(dest).replace(chr(39), chr(39) + chr(39))}'")
    finally:
        conn.close()


def _build_bundle(dest_zip: Path) -> None:
    """Build the full-state .zip: snapshot db + photos/ + HA Fernet key."""
    settings = get_settings()
    fd, tmp = tempfile.mkstemp(suffix=".db", prefix="keeper-backup-")
    tmp_path = Path(tmp)
    try:
        os.close(fd)
        _vacuum_into(tmp_path)
        photos = settings.photos_dir
        key = settings.data_dir / KEY_FILENAME
        with zipfile.ZipFile(dest_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(tmp_path, arcname="keeper.db")
            if key.is_file():
                zf.write(key, arcname=KEY_FILENAME)
            if photos.is_dir():
                for p in sorted(photos.rglob("*")):
                    if p.is_file():
                        zf.write(p, arcname=f"photos/{p.relative_to(photos).as_posix()}")
    finally:
        tmp_path.unlink(missing_ok=True)


@router.get("/settings/backup")
def backup_page(request: Request, user: User = Depends(require_admin)):
    """Admin-only backup page: current state sizes + download options."""
    settings = get_settings()
    db_path = _db_path(settings)
    photos = settings.photos_dir
    photos_files = sorted(p for p in photos.rglob("*") if p.is_file()) if photos.is_dir() else []
    db_bytes = db_path.stat().st_size if db_path.exists() else 0
    photo_bytes = sum(p.stat().st_size for p in photos_files)
    flash = get_flash(request)
    response = templates.TemplateResponse(
        request,
        "settings_backup.html",
        {
            "user": user,
            "settings": settings,
            "flash": flash,
            "db_bytes": db_bytes,
            "db_human": _human(db_bytes),
            "photo_count": len(photos_files),
            "photo_bytes": _human(photo_bytes),
        },
    )
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


@router.get("/settings/backup/download")
async def download_backup(
    request: Request,
    user: User = Depends(require_admin),
    format: str = Query("db", pattern="^(db|zip)$"),
):
    """Stream a fresh backup download (``?format=db`` or ``?format=zip``)."""
    ts = _timestamp()
    if format == "zip":
        fd, tmp = tempfile.mkstemp(suffix=".zip", prefix="keeper-backup-")
        tmp_path = Path(tmp)
        os.close(fd)
        await run_in_threadpool(_build_bundle, tmp_path)
        filename = f"reptile-keeper-backup-{ts}.zip"
        media_type = "application/zip"
    else:
        fd, tmp = tempfile.mkstemp(suffix=".db", prefix="keeper-backup-")
        tmp_path = Path(tmp)
        os.close(fd)
        await run_in_threadpool(_vacuum_into, tmp_path)
        filename = f"reptile-keeper-{ts}.db"
        media_type = "application/x-sqlite3"
    return FileResponse(
        tmp_path,
        filename=filename,
        media_type=media_type,
        background=BackgroundTask(tmp_path.unlink, missing_ok=True),
    )


def _human(n: float) -> str:
    """1234 -> '1.2 KB' style sizing for the backup page."""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024

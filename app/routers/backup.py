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
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from ..auth import FLASH_COOKIE, flash_redirect, get_flash, require_admin
from ..config import get_settings
from ..database import engine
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


def _check_sqlite(path: Path) -> None:
    """Reject anything that is not a healthy SQLite database file."""
    with open(path, "rb") as f:
        header = f.read(16)
    if header[:16] != b"SQLite format 3\x00":
        raise HTTPException(status_code=400, detail="Upload is not a SQLite database file.")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        (result,) = conn.execute("PRAGMA integrity_check").fetchone()
    finally:
        conn.close()
    if result != "ok":
        raise HTTPException(
            status_code=400,
            detail=f"Backup database failed integrity check: {result}",
        )


def _extract_bundle(zip_path: Path, dest: Path) -> Path:
    """Safely extract a .zip bundle; return the path of the extracted keeper.db."""
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = info.filename
            if name.endswith("/"):
                continue
            if name.startswith("/") or ".." in Path(name).parts:
                raise HTTPException(status_code=400, detail=f"Bundle contains an unsafe path: {name}")
        zf.extractall(dest)
    db = dest / "keeper.db"
    if not db.is_file():
        raise HTTPException(status_code=400, detail="Bundle does not contain keeper.db.")
    return db


def _replace_file(src: Path, dest: Path, mode: int | None = None) -> None:
    """Copy ``src`` into ``dest``'s directory and atomically rename it over ``dest``.

    Same-filesystem rename means readers never observe a half-written file.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".restore-", suffix=dest.suffix, dir=dest.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out:
            shutil.copyfileobj(src.open("rb"), out)
            out.flush()
            os.fsync(out.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _replace_photos_dir(src: Path, dest: Path) -> None:
    """Swap the photos directory in place: rename current out, new in, drop old."""
    src.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        old = dest.with_name(f".photos-old-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}")
        os.replace(dest, old)
        try:
            os.replace(src, dest)
        except Exception:
            os.replace(old, dest)  # put the original back
            raise
        shutil.rmtree(old, ignore_errors=True)
    else:
        os.replace(src, dest)


def _run_alembic_upgrade() -> None:
    """Bring a restored (possibly older) database up to the current schema."""
    from alembic import command
    from alembic.config import Config as AlembicConfig

    cfg = AlembicConfig(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    command.upgrade(cfg, "head")


def _swap_data(tmp_db: Path, tmp_key: Path | None, tmp_photos: Path | None) -> None:
    """Replace the live state under ``/data`` with the validated backup pieces.

    Runs in the threadpool. Closes the SQLAlchemy pool first so no pooled
    connection keeps the old database file open, drops the WAL sidecars
    (stale -wal files are replayed onto the renamed-in file by name), swaps
    each piece with a same-directory atomic rename, then verifies the live
    database read-only.
    """
    settings = get_settings()
    data_dir = settings.data_dir
    data_dir.mkdir(parents=True, exist_ok=True)

    engine.dispose()  # close every pooled connection to the old file

    try:
        # The backup is a clean snapshot (VACUUM INTO: no WAL). The live db's
        # WAL sidecars would otherwise survive the swap: SQLite matches
        # -wal/-shm files by name, so the next open would replay the stale
        # WAL onto the restored file and corrupt it. Drop them before the
        # rename, so no sidecar exists when the restored file appears.
        # (Any in-flight writes to the old database are discarded by the
        # restore anyway.)
        for sidecar in ("keeper.db-wal", "keeper.db-shm"):
            (data_dir / sidecar).unlink(missing_ok=True)
        _replace_file(tmp_db, data_dir / "keeper.db")
        if tmp_key is not None:
            _replace_file(tmp_key, data_dir / KEY_FILENAME, mode=0o600)
        if tmp_photos is not None:
            _replace_photos_dir(tmp_photos, settings.photos_dir)
    except HTTPException:
        raise
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Could not replace live data: {e}")

    _check_sqlite(data_dir / "keeper.db")  # re-verify the file that actually landed

    try:
        _run_alembic_upgrade()
    except HTTPException:
        raise
    except Exception as e:  # older backup that failed schema migration
        raise HTTPException(status_code=400, detail=f"Database restored, but schema upgrade failed: {e}")


@router.post("/settings/backup/restore")
async def restore_backup(
    file: UploadFile = File(...),
    user: User = Depends(require_admin),
):
    """Admin-only restore from a ``.db`` or ``.zip`` backup uploaded via the UI."""
    name = (file.filename or "").lower()
    if not (name.endswith(".db") or name.endswith(".zip")):
        raise HTTPException(status_code=400, detail="Upload a .db snapshot or a .zip full backup.")

    work = Path(tempfile.mkdtemp(prefix="keeper-restore-"))
    try:
        fd, raw_name = tempfile.mkstemp(prefix="upload-", dir=work)
        raw = Path(raw_name)
        with os.fdopen(fd, "wb") as out:
            shutil.copyfileobj(file.file, out)

        if name.endswith(".zip"):
            extract = work / "bundle"
            extract.mkdir()
            db_src = await run_in_threadpool(_extract_bundle, raw, extract)
            key_src = extract / KEY_FILENAME
            if not key_src.is_file():
                key_src = None
            photos_src = extract / "photos"
            if not photos_src.is_dir():
                photos_src = None
        else:
            db_src = raw
            key_src = None
            photos_src = None

        # Validate the backup before touching anything under /data.
        _check_sqlite(db_src)

        # Stage the pieces to swap in (all inside the OS temp dir).
        stage_db = work / "stage-keeper.db"
        shutil.copy2(db_src, stage_db)
        stage_key = None
        if key_src is not None:
            stage_key = work / "stage-key"
            shutil.copy2(key_src, stage_key)
        stage_photos = None
        if photos_src is not None:
            stage_photos = work / "stage-photos"
            shutil.copytree(photos_src, stage_photos)

        await run_in_threadpool(_swap_data, stage_db, stage_key, stage_photos)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Restore failed: {e}")
    finally:
        shutil.rmtree(work, ignore_errors=True)

    return flash_redirect(
        "/settings/backup",
        "Backup restored successfully — the database (and photos/HA key, if the backup included them) "
        "is now the restored copy.",
    )


def _human(n: float) -> str:
    """1234 -> '1.2 KB' style sizing for the backup page."""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024

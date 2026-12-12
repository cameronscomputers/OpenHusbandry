"""Admin settings + Git update checker.

The deployment is a git checkout rebuilt with ``docker compose up -d --build``
(see AGENTS.md), so there is no in-app package manager. Instead this router:

* serves the admin Settings → System page (version + update card),
* checks GitHub for the latest release (5s timeout, graceful offline
  handling, result cached in memory for the session),
* writes a request file (``<data_dir>/.update-requested``) that a host-side
  watcher picks up to run the actual ``git pull && rebuild``,
* toggles automatic updates via ``<data_dir>/.update-config`` — the watcher
  reads it and installs new releases on its own periodic GitHub checks,
* exposes a small JSON status endpoint that polls ``<data_dir>/update.log``
  (written by that watcher) so the page can follow progress.

Nothing here runs git or docker directly — the app container has neither, and
``./data`` is the only writable bridge between app and host.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse

from ..auth import FLASH_COOKIE, flash_redirect, get_flash, require_admin
from ..config import APP_VERSION, get_settings
from ..models import User

from ..jinja import templates  # shared env — see app/jinja.py

router = APIRouter()

GITHUB_LATEST_RELEASE = (
    "https://api.github.com/repos/cameronscomputers/OpenHusbandry/releases/latest"
)
CHECK_TIMEOUT = 5.0  # seconds — never block a page load on GitHub
CHECK_CACHE_TTL = 300.0  # reuse a check result for 5 minutes

# In-memory cache of the last successful (or failed) check.
_check_cache: dict = {"result": None, "error": None, "checked_at": None}


def _parse_version(tag: str | None) -> tuple[int, ...] | None:
    """Parse ``v1.2.3`` / ``1.2.3`` into a comparable int tuple; None if odd."""
    if not tag:
        return None
    text = tag.strip().lower().lstrip("v")
    parts = text.split("-", 1)[0].split(".")
    try:
        return tuple(int(p) for p in parts)
    except ValueError:
        return None


def _fetch_latest_release() -> dict:
    """Fetch the latest release from GitHub. Raises httpx.HTTPError offline."""
    with httpx.Client(timeout=CHECK_TIMEOUT, follow_redirects=True) as client:
        response = client.get(
            GITHUB_LATEST_RELEASE,
            headers={"Accept": "application/vnd.github+json"},
        )
        response.raise_for_status()
        data = response.json()
    return {
        "tag": data.get("tag_name") or "",
        "body": data.get("body") or "",
        "html_url": data.get("html_url") or "",
        "published_at": data.get("published_at") or "",
    }


def _cached_check(force: bool = False) -> dict:
    """Return the cached check result, refreshing when stale or forced."""
    now = datetime.now(timezone.utc)
    checked_at = _check_cache["checked_at"]
    fresh = (
        checked_at is not None
        and (now - checked_at).total_seconds() < CHECK_CACHE_TTL
    )
    if not force and fresh and (_check_cache["result"] or _check_cache["error"]):
        return {
            "result": _check_cache["result"],
            "error": _check_cache["error"],
            "checked_at": checked_at,
        }
    try:
        result = _fetch_latest_release()
        _check_cache.update(result=result, error=None, checked_at=now)
    except (httpx.HTTPError, ValueError) as exc:
        # Offline / rate-limited / bad JSON: keep the page usable and let the
        # admin retry. Don't clobber a previously good result.
        _check_cache.update(error=str(exc), checked_at=now)
    return {
        "result": _check_cache["result"],
        "error": _check_cache["error"],
        "checked_at": _check_cache["checked_at"],
    }


def _update_requested_path(settings) -> Path:
    return Path(settings.data_dir) / ".update-requested"


def _update_log_path(settings) -> Path:
    return Path(settings.data_dir) / "update.log"


def _update_config_path(settings) -> Path:
    """File bridge for the host-side watcher: {"auto_update": true|false}."""
    return Path(settings.data_dir) / ".update-config"


def _read_auto_update(settings) -> bool:
    try:
        data = json.loads(_update_config_path(settings).read_text())
        return bool(data.get("auto_update"))
    except (OSError, ValueError):
        return False


@router.get("/settings")
def settings_page(request: Request, user: User = Depends(require_admin)):
    """Admin Settings → System page: version info + the update card."""
    settings = get_settings()
    check = _cached_check()
    latest = check["result"]
    update_available = False
    if latest and latest.get("tag"):
        latest_ver = _parse_version(latest["tag"])
        current_ver = _parse_version(APP_VERSION)
        update_available = bool(
            latest_ver and current_ver and latest_ver > current_ver
        )
    response = templates.TemplateResponse(
        request,
        "settings_system.html",
        {
            "user": user,
            "settings": settings,
            "flash": get_flash(request),
            "app_version": APP_VERSION,
            "latest": latest,
            "check_error": check["error"],
            "checked_at": (
                check["checked_at"].isoformat() if check["checked_at"] else None
            ),
            "update_available": update_available,
            "update_requested": _update_requested_path(settings).exists(),
            "auto_update": _read_auto_update(settings),
        },
    )
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
    return response


@router.post("/settings/update/check")
def update_check(user: User = Depends(require_admin)):
    """Force a fresh GitHub release check, then back to the settings page."""
    check = _cached_check(force=True)
    if check["error"]:
        return flash_redirect(
            "/settings", f"Could not reach GitHub: {check['error']}"
        )
    latest = check["result"] or {}
    tag = latest.get("tag") or "a release"
    return flash_redirect("/settings", f"Checked for updates — latest is {tag}.")


@router.post("/settings/update/trigger")
def update_trigger(request: Request, user: User = Depends(require_admin)):
    """Ask the host-side updater to pull and rebuild.

    Writes ``<data_dir>/.update-requested`` (timestamp + target tag + who
    asked). The watcher on the host reads it, runs the git pull / rebuild,
    and logs progress to ``update.log``. The file is removed once handled.
    """
    settings = get_settings()
    check = _cached_check()
    latest = check["result"] or {}
    payload = {
        "requested_at": datetime.now(timezone.utc).isoformat(),
        "requested_by": user.email,
        "target": latest.get("tag") or "latest",
        "current_version": APP_VERSION,
    }
    try:
        _update_requested_path(settings).write_text(json.dumps(payload, indent=2))
    except OSError as exc:
        return flash_redirect("/settings", f"Could not write update request: {exc}")
    return flash_redirect(
        "/settings",
        "Update requested. The host will pull and rebuild shortly — "
        "this page will reload once the app is back.",
    )


@router.post("/settings/update/auto")
def update_auto(
    request: Request,
    auto_update: str = Form("0"),
    user: User = Depends(require_admin),
):
    """Toggle automatic updates (the host watcher checks GitHub periodically).

    The setting is written to ``<data_dir>/.update-config`` — the same file
    bridge the watcher uses — so it takes effect without an app restart.
    """
    settings = get_settings()
    enabled = auto_update == "1"
    payload = json.dumps({"auto_update": enabled}, indent=2)
    try:
        _update_config_path(settings).write_text(payload)
    except OSError as exc:
        return flash_redirect("/settings", f"Could not save auto-update setting: {exc}")
    if enabled:
        return flash_redirect(
            "/settings",
            "Automatic updates enabled — the host will check for new "
            "releases periodically and install them automatically.",
        )
    return flash_redirect("/settings", "Automatic updates disabled.")


@router.get("/settings/update/status")
def update_status(user: User = Depends(require_admin)):
    """JSON poll for the page: has the request been handled, and log tail."""
    settings = get_settings()
    requested = _update_requested_path(settings).exists()
    log_path = _update_log_path(settings)
    log_tail: list[str] = []
    log_mtime: str | None = None
    if log_path.is_file():
        try:
            lines = log_path.read_text(errors="replace").splitlines()
            log_tail = lines[-40:]
            log_mtime = datetime.fromtimestamp(
                log_path.stat().st_mtime, tz=timezone.utc
            ).isoformat()
        except OSError:
            pass
    return JSONResponse(
        {
            "requested": requested,
            "log_tail": log_tail,
            "log_mtime": log_mtime,
            "app_version": APP_VERSION,
        }
    )
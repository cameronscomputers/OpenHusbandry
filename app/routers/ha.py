"""Home Assistant settings (M6 Part A).

Connection settings (URL / token / notify target) stay admin-only; keepers
can view and manage entity mappings for enclosures they own or that are
shared with them at ``edit`` permission. Mapped sensors can themselves be
shared with other users (``ResourceShare`` ``resource_type="ha_sensor"``).

Page loads read the ``ha_cache`` table only, never HA. The live calls
happen in three places: Test Connection, the entity-picker search API,
and (from M5's alert engine) the notify push. All routes are plain
``def`` endpoints so FastAPI runs them in a worker threadpool and the
blocking httpx calls can't stall the event loop.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..auth import flash_redirect, require_admin, require_writer
from ..config import get_settings
from ..database import get_db
from ..ha import (
    HAError,
    decrypt_token,
    encrypt_token,
    ha_info,
    ha_notify_services,
    ha_states,
    sensor_entities,
)
from ..models import (
    Enclosure,
    HAEntityMapping,
    HASettings,
    HACache,
    ResourceShare,
    User,
    utcnow,
)
from ..scoping import can_edit, can_manage, can_view, owner_display_name, share_targets

router = APIRouter()

KINDS = ("temperature", "humidity", "thermostat")


def _get_or_none(db: Session) -> HASettings | None:
    return db.get(HASettings, 1)


def _mask_token(ha: HASettings | None) -> str | None:
    """Masked token for the UI (PLAN.md: ••••••••a1b2) or None if unset."""
    if ha is None or not ha.token_ciphertext:
        return None
    try:
        token = decrypt_token(ha.token_ciphertext)
    except Exception:
        return "undecryptable (re-enter the token)"
    return "••••••••" + token[-4:] if len(token) >= 4 else "••••••••"


def _parse_threshold(value: str, field: str) -> float | None:
    value = value.strip()
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        raise ValueError(f"{field} must be a number.")


def _enclosure_owned(db: Session, user: User, enclosure_id: int) -> bool:
    """Admins pass everything; everyone else must own the enclosure or have
    been shared with ``edit`` permission on it (sensors follow their
    enclosure's access rules)."""
    if user.role == "admin":
        return True
    enclosure = db.get(Enclosure, enclosure_id)
    if enclosure is None:
        return False
    return can_edit(db, user, enclosure)


def _mapping_share_context(db: Session, user: User, mapping: HAEntityMapping) -> dict:
    """Share-control context for one mapped sensor (feeds the ``share_controls``
    macro). Ownership derives from the parent enclosure — mappings have no
    ``owner_id`` of their own."""
    enclosure = db.get(Enclosure, mapping.enclosure_id)
    can = enclosure is not None and can_edit(db, user, enclosure)
    shares = (
        db.scalars(
            select(ResourceShare).where(
                ResourceShare.resource_type == "ha_sensor",
                ResourceShare.resource_id == mapping.id,
            )
        ).all()
        if can
        else []
    )
    manage = bool(can and can_manage(user))
    return {
        "shares": shares,
        "other_users": (
            share_targets(
                db,
                user,
                db.get(User, enclosure.owner_id) if enclosure is not None else None,
                shares,
            )
            if manage
            else []
        ),
        "can_manage_shares": manage,
        "owner_name": (
            owner_display_name(db, user, enclosure) if enclosure is not None else None
        ),
        "share_action": f"/settings/ha/mappings/{mapping.id}/share",
        "unshare_action": f"/settings/ha/mappings/{mapping.id}/unshare",
    }


def _page_context(request: Request, db: Session, user: User, flash: str | None) -> dict:
    ha = _get_or_none(db)
    enclosure_q = select(Enclosure).order_by(Enclosure.name)
    if user.role != "admin":
        # Owned enclosures plus any shared with this user (view or edit).
        owned_ids = set(db.scalars(select(Enclosure.id).where(Enclosure.owner_id == user.id)).all())
        shared_ids = set(
            db.scalars(
                select(ResourceShare.resource_id).where(
                    ResourceShare.resource_type == "enclosure",
                    ResourceShare.shared_with_user_id == user.id,
                )
            ).all()
        )
        allowed = owned_ids | shared_ids
        enclosures = [e for e in db.scalars(enclosure_q).all() if e.id in allowed]
        mappings = [
            m
            for m in db.scalars(select(HAEntityMapping).order_by(HAEntityMapping.entity_id)).all()
            if m.enclosure_id in allowed
        ]
    else:
        enclosures = db.scalars(enclosure_q).all()
        mappings = db.scalars(select(HAEntityMapping).order_by(HAEntityMapping.entity_id)).all()
    cache_ids = [m.entity_id for m in mappings]
    cache: dict[str, HACache] = {}
    if cache_ids:
        rows = db.scalars(select(HACache).where(HACache.entity_id.in_(cache_ids))).all()
        cache = {c.entity_id: c for c in rows}
    enclosure_names = {e.id: e.name for e in enclosures}
    mapping_rows = []
    for m in mappings:
        c = cache.get(m.entity_id)
        mapping_rows.append(
            {
                "mapping": m,
                "enclosure_name": enclosure_names.get(m.enclosure_id, "—"),
                "cached": c,
                **_mapping_share_context(db, user, m),
            }
        )
    return {
        "user": user,
        "settings": get_settings(),
        "flash": flash,
        "ha": ha,
        "token_masked": _mask_token(ha),
        "enclosures": enclosures,
        "mapping_rows": mapping_rows,
        "kinds": KINDS,
    }


@router.get("/settings/ha")
def ha_settings_page_legacy(request: Request):
    """Old bookmark → merged Notifications & Integrations page (HA section).

    No auth check here: the merged page redirects unauthenticated visitors to
    /login itself, and viewers may now see the read-only HA section.
    """
    return RedirectResponse("/settings/notifications#home-assistant", status_code=303)


@router.post("/settings/ha")
def ha_settings_save(
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    base_url: str = Form(""),
    token: str = Form(""),
    notify_service: str = Form(""),
    poll_interval_seconds: str = Form("120"),
):
    base_url = base_url.strip()
    if not base_url or not base_url.startswith(("http://", "https://")):
        return flash_redirect("/settings/notifications#home-assistant", "Enter a valid HA base URL (http:// or https://).")
    try:
        interval = int(poll_interval_seconds)
    except ValueError:
        interval = 120
    if interval < 30:
        interval = 30
    existing = _get_or_none(db)
    if existing is None:
        existing = HASettings(id=1, updated_at=utcnow())
        db.add(existing)
    if token.strip():
        existing.token_ciphertext = encrypt_token(token.strip())
    elif existing.token_ciphertext is None or not existing.token_ciphertext:
        return flash_redirect("/settings/notifications#home-assistant", "Enter the long-lived access token.")
    existing.base_url = base_url
    existing.notify_service = notify_service.strip() or None
    existing.poll_interval_seconds = interval
    existing.updated_at = utcnow()
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect("/settings/notifications#home-assistant", "Could not save HA settings.")
    return flash_redirect("/settings/notifications#home-assistant", "Home Assistant settings saved.")


@router.post("/settings/ha/test")
def ha_settings_test(
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    base_url: str = Form(""),
    token: str = Form(""),
):
    base_url = base_url.strip().rstrip("/")
    token = token.strip()
    if not token:
        existing = _get_or_none(db)
        if existing is None or not existing.base_url:
            return flash_redirect(
                "/settings/notifications#home-assistant", "Nothing to test yet — enter a base URL and token first."
            )
        base_url = existing.base_url.rstrip("/")
        try:
            token = decrypt_token(existing.token_ciphertext)
        except Exception:
            return flash_redirect(
                "/settings/notifications#home-assistant", "The stored token can't be decrypted — enter a new token."
            )
    try:
        info = ha_info(base_url, token)
        states = ha_states(base_url, token)
        sensors = sensor_entities(states)
        version = info.get("version") or "unknown version"
        return flash_redirect(
            "/settings/notifications#home-assistant",
            f"Connected to Home Assistant {version} — {len(sensors)} sensor entities found.",
        )
    except HAError as exc:
        return flash_redirect("/settings/notifications#home-assistant", f"Test failed: {exc}")
    except Exception as exc:  # connection refused, DNS, timeout
        return flash_redirect(
            "/settings/notifications#home-assistant", f"Test failed: could not reach {base_url} ({type(exc).__name__})"
        )


@router.get("/api/settings/ha/entities")
def ha_entity_picker(
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    q: str = Query(""),
    limit: int = Query(50, le=100),
):
    """Live entity picker (PLAN.md: only sensor.*, only id/state/unit)."""
    ha = _get_or_none(db)
    if ha is None or not ha.base_url:
        return JSONResponse({"error": "No Home Assistant connection configured."}, status_code=400)
    try:
        token = decrypt_token(ha.token_ciphertext)
    except Exception:
        return JSONResponse(
            {"error": "Stored token undecryptable — re-enter it in Settings."}, status_code=400
        )
    try:
        states = ha_states(ha.base_url, token)
    except HAError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    except Exception as exc:
        return JSONResponse(
            {"error": f"Could not reach Home Assistant ({type(exc).__name__})"}, status_code=502
        )
    entities = sensor_entities(states)
    q = q.strip().lower()
    if q:
        entities = [
            e
            for e in entities
            if q in e["entity_id"].lower() or q in e["friendly_name"].lower()
        ]
    entities = entities[: max(1, limit)]
    return {"count": len(entities), "entities": entities}


@router.get("/api/settings/ha/notify-services")
def ha_notify_service_picker(
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    q: str = Query(""),
):
    """Live list of the HA ``notify.*`` service ids (for the notify target)."""
    ha = _get_or_none(db)
    if ha is None or not ha.base_url:
        return JSONResponse({"error": "No Home Assistant connection configured."}, status_code=400)
    try:
        token = decrypt_token(ha.token_ciphertext)
    except Exception:
        return JSONResponse(
            {"error": "Stored token undecryptable — re-enter it in Settings."}, status_code=400
        )
    try:
        services = ha_notify_services(ha.base_url, token)
    except HAError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    except Exception as exc:
        return JSONResponse(
            {"error": f"Could not reach Home Assistant ({type(exc).__name__})"}, status_code=502
        )
    q = q.strip().lower()
    if q:
        services = [s for s in services if q in s.lower()]
    return {"count": len(services), "services": services}


@router.post("/settings/ha/mappings")
def ha_mapping_create(
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    entity_id: str = Form(""),
    enclosure_id: str = Form(""),
    kind: str = Form("temperature"),
    unit: str = Form(""),
    display_name: str = Form(""),
    min_value: str = Form(""),
    max_value: str = Form(""),
):
    entity_id = entity_id.strip().lower()
    if kind not in KINDS:
        return flash_redirect("/settings/notifications#home-assistant", "Choose a valid kind (temp / humidity / thermostat).")
    if not entity_id or "." not in entity_id or " " in entity_id:
        return flash_redirect("/settings/notifications#home-assistant", "Pick an entity from the browser (or type a valid entity_id).")
    if db.get(Enclosure, _to_int(enclosure_id)) is None:
        return flash_redirect("/settings/notifications#home-assistant", "Choose an enclosure.")
    if not _enclosure_owned(db, user, _to_int(enclosure_id)):
        return flash_redirect("/settings/notifications#home-assistant", "Choose an enclosure you manage.")
    try:
        lo = _parse_threshold(min_value, "Minimum")
        hi = _parse_threshold(max_value, "Maximum")
    except ValueError as exc:
        return flash_redirect("/settings/notifications#home-assistant", str(exc))
    if lo is not None and hi is not None and lo >= hi:
        return flash_redirect("/settings/notifications#home-assistant", "Minimum must be below maximum.")
    mapping = HAEntityMapping(
        entity_id=entity_id,
        enclosure_id=_to_int(enclosure_id),
        kind=kind,
        unit=unit.strip() or None,
        display_name=display_name.strip() or None,
        min_value=lo,
        max_value=hi,
        is_active=True,
        created_at=utcnow(),
    )
    db.add(mapping)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return flash_redirect("/settings/notifications#home-assistant", f"{entity_id} is already mapped.")
    return flash_redirect("/settings/notifications#home-assistant", f"Mapped {entity_id}.")


@router.post("/settings/ha/mappings/{mapping_id}")
def ha_mapping_update(
    mapping_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    enclosure_id: str = Form(""),
    kind: str = Form("temperature"),
    unit: str = Form(""),
    display_name: str = Form(""),
    min_value: str = Form(""),
    max_value: str = Form(""),
    is_active: str = Form("on"),
):
    mapping = db.get(HAEntityMapping, mapping_id)
    if mapping is None:
        return flash_redirect("/settings/notifications#home-assistant", "Mapping not found.")
    if not _enclosure_owned(db, user, mapping.enclosure_id):
        return flash_redirect("/settings/notifications#home-assistant", "You don't have permission to edit this mapping.")
    if kind not in KINDS:
        return flash_redirect("/settings/notifications#home-assistant", "Choose a valid kind.")
    if db.get(Enclosure, _to_int(enclosure_id)) is None:
        return flash_redirect("/settings/notifications#home-assistant", "Choose an enclosure.")
    if not _enclosure_owned(db, user, _to_int(enclosure_id)):
        return flash_redirect("/settings/notifications#home-assistant", "Choose an enclosure you manage.")
    try:
        lo = _parse_threshold(min_value, "Minimum")
        hi = _parse_threshold(max_value, "Maximum")
    except ValueError as exc:
        return flash_redirect("/settings/notifications#home-assistant", str(exc))
    if lo is not None and hi is not None and lo >= hi:
        return flash_redirect("/settings/notifications#home-assistant", "Minimum must be below maximum.")
    mapping.enclosure_id = _to_int(enclosure_id)
    mapping.kind = kind
    mapping.unit = unit.strip() or None
    mapping.display_name = display_name.strip() or None
    mapping.min_value = lo
    mapping.max_value = hi
    mapping.is_active = is_active == "on"
    db.commit()
    return flash_redirect("/settings/notifications#home-assistant", f"Updated {mapping.entity_id}.")


@router.post("/settings/ha/mappings/{mapping_id}/delete")
def ha_mapping_delete(
    mapping_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
):
    mapping = db.get(HAEntityMapping, mapping_id)
    if mapping is None:
        return flash_redirect("/settings/notifications#home-assistant", "Mapping not found.")
    if not _enclosure_owned(db, user, mapping.enclosure_id):
        return flash_redirect("/settings/notifications#home-assistant", "You don't have permission to remove this mapping.")
    db.delete(mapping)
    db.commit()
    return flash_redirect("/settings/notifications#home-assistant", f"Removed {mapping.entity_id}.")


# ---------- Sharing ----------


@router.post("/settings/ha/mappings/{mapping_id}/share")
def ha_mapping_share(
    mapping_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    user_id: int = Form(...),
    permission: str = Form("view"),
):
    if permission not in ("view", "edit"):
        permission = "view"
    mapping = db.get(HAEntityMapping, mapping_id)
    if mapping is None:
        return flash_redirect("/settings/notifications#home-assistant", "Mapping not found.")
    enclosure = db.get(Enclosure, mapping.enclosure_id)
    if enclosure is None or not can_view(db, user, enclosure):
        return flash_redirect("/settings/notifications#home-assistant", "Mapping not found.")
    if not can_edit(db, user, enclosure) or not can_manage(user):
        return flash_redirect("/settings/notifications#home-assistant", "Only the owner or an admin can manage shares.")
    target = db.get(User, user_id)
    if target is None:
        return flash_redirect("/settings/notifications#home-assistant", "Unknown user.")
    if enclosure.owner_id == target.id:
        return flash_redirect("/settings/notifications#home-assistant", "That user already owns this sensor's enclosure.")
    existing = db.scalar(
        select(ResourceShare).where(
            ResourceShare.resource_type == "ha_sensor",
            ResourceShare.resource_id == mapping.id,
            ResourceShare.shared_with_user_id == target.id,
        )
    )
    if existing is not None:
        existing.permission = permission
    else:
        db.add(
            ResourceShare(
                resource_type="ha_sensor",
                resource_id=mapping.id,
                shared_with_user_id=target.id,
                permission=permission,
                created_at=utcnow(),
            )
        )
    db.commit()
    return flash_redirect(
        "/settings/notifications#home-assistant",
        f"Shared {mapping.entity_id} with {target.display_name or target.email} ({permission}).",
    )


@router.post("/settings/ha/mappings/{mapping_id}/unshare")
def ha_mapping_unshare(
    mapping_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_writer),
    user_id: int = Form(...),
):
    mapping = db.get(HAEntityMapping, mapping_id)
    if mapping is None:
        return flash_redirect("/settings/notifications#home-assistant", "Mapping not found.")
    enclosure = db.get(Enclosure, mapping.enclosure_id)
    if enclosure is None or not can_view(db, user, enclosure):
        return flash_redirect("/settings/notifications#home-assistant", "Mapping not found.")
    if not can_edit(db, user, enclosure) or not can_manage(user):
        return flash_redirect("/settings/notifications#home-assistant", "Only the owner or an admin can manage shares.")
    share = db.scalar(
        select(ResourceShare).where(
            ResourceShare.resource_type == "ha_sensor",
            ResourceShare.resource_id == mapping.id,
            ResourceShare.shared_with_user_id == user_id,
        )
    )
    if share is None:
        return flash_redirect("/settings/notifications#home-assistant", "That share no longer exists.")
    db.delete(share)
    db.commit()
    return flash_redirect("/settings/notifications#home-assistant", f"Removed the share on {mapping.entity_id}.")


def _to_int(value: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1

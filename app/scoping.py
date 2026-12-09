"""Shared ownership-scoping and permission helpers.

Every ownable resource (enclosure, reptile, feeder) carries an
``owner_id`` column plus optional ``ResourceShare`` rows granting other
users access. All routers go through these helpers so that list,
detail and mutation endpoints agree on who can see or touch a row:

- a row is *visible* to its owner, to any user it is shared with, and
  to admins with the "All Keepers" toggle enabled;
- a row is *editable* by its owner, admins, and users shared with
  ``edit`` permission;
- share controls are managed by admins and keepers.
"""
from __future__ import annotations

from sqlalchemy import false, select
from sqlalchemy.orm import Session

from .models import ResourceShare, User

RESOURCE_TYPES = ("enclosure", "reptile", "feeder", "ha_sensor")


def visible_ids(
    db: Session,
    user: User,
    model,
    resource_type: str,
    all_keepers: bool = False,
) -> set[int] | None:
    """Ids of ``model`` rows visible to ``user``, or ``None`` = everything.

    ``None`` is returned only for admins with ``all_keepers`` — callers
    should treat it as "no filter". Everyone else (admin included) sees
    the union of rows they own and rows shared with them.
    """
    if user.role == "admin" and all_keepers:
        return None
    ids = set(
        db.scalars(select(model.id).where(model.owner_id == user.id)).all()
    )
    shared = db.scalars(
        select(ResourceShare.resource_id).where(
            ResourceShare.resource_type == resource_type,
            ResourceShare.shared_with_user_id == user.id,
        )
    ).all()
    ids.update(shared)
    return ids


def scoped_filter(
    model,
    user: User,
    db: Session,
    resource_type: str,
    all_keepers: bool = False,
):
    """A SQLAlchemy filter limiting ``model`` rows to those visible to
    ``user``, or ``None`` when no restriction applies."""
    ids = visible_ids(db, user, model, resource_type, all_keepers)
    if ids is None:
        return None
    if not ids:
        return false()
    return model.id.in_(ids)


def editable_ids(
    db: Session,
    user: User,
    model,
    resource_type: str,
    all_keepers: bool = False,
) -> set[int] | None:
    """Ids of ``model`` rows ``user`` may edit, or ``None`` = everything.

    ``None`` is returned only for admins with ``all_keepers``. Everyone else
    (admin included) gets the union of rows they own and rows shared with
    them at the ``edit`` permission level — a plain ``view`` share is not
    enough to make a row an editing target.
    """
    if user.role == "admin" and all_keepers:
        return None
    ids = set(
        db.scalars(select(model.id).where(model.owner_id == user.id)).all()
    )
    shared = db.scalars(
        select(ResourceShare.resource_id).where(
            ResourceShare.resource_type == resource_type,
            ResourceShare.shared_with_user_id == user.id,
            ResourceShare.permission == "edit",
        )
    ).all()
    ids.update(shared)
    return ids


def scoped_edit_filter(
    model,
    user: User,
    db: Session,
    resource_type: str,
    all_keepers: bool = False,
):
    """A SQLAlchemy filter limiting ``model`` rows to those ``user`` may
    edit, or ``None`` when no restriction applies."""
    ids = editable_ids(db, user, model, resource_type, all_keepers)
    if ids is None:
        return None
    if not ids:
        return false()
    return model.id.in_(ids)


def can_view(db: Session, user: User, resource) -> bool:
    """True if ``user`` may read ``resource`` (an entity with ``owner_id``)."""
    if user.role == "admin":
        return True
    if resource.owner_id == user.id:
        return True
    model = type(resource)
    resource_type = getattr(model, "SHARE_RESOURCE_TYPE", None)
    if resource_type is None:
        # Fall back to the table name ("enclosures" -> "enclosure",
        # "feeder_items" -> "feeder") so unmapped models still work.
        table = getattr(model, "__tablename__", "")
        resource_type = (
            "feeder" if table == "feeder_items" else table[:-1]
        )
    return db.scalar(
        select(ResourceShare.id).where(
            ResourceShare.resource_type == resource_type,
            ResourceShare.resource_id == resource.id,
            ResourceShare.shared_with_user_id == user.id,
        )
    ) is not None


def can_edit(db: Session, user: User, resource) -> bool:
    """True if ``user`` may modify ``resource``.

    Owners and admins always edit; shared users need the ``edit``
    permission (a plain ``view`` share is read-only).
    """
    if user.role == "admin":
        return True
    if resource.owner_id == user.id:
        return True
    model = type(resource)
    resource_type = getattr(model, "SHARE_RESOURCE_TYPE", None)
    if resource_type is None:
        table = getattr(model, "__tablename__", "")
        resource_type = (
            "feeder" if table == "feeder_items" else table[:-1]
        )
    return db.scalar(
        select(ResourceShare.permission).where(
            ResourceShare.resource_type == resource_type,
            ResourceShare.resource_id == resource.id,
            ResourceShare.shared_with_user_id == user.id,
            ResourceShare.permission == "edit",
        )
    ) is not None


def can_manage(user: User) -> bool:
    """Share controls are available to admins and keepers (not viewers)."""
    return user.role in ("admin", "keeper")


def owner_display_name(db: Session, user: User, resource) -> str | None:
    """Display name of the resource owner, or None if it has no owner."""
    if resource.owner_id is None:
        return None
    owner = db.get(User, resource.owner_id)
    if owner is None:
        return None
    return owner.display_name or owner.email

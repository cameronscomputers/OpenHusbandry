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

Schedules are the exception: they carry no ``owner_id`` of their own.
Visibility derives from the linked reptile/enclosure plus optional
``ResourceShare`` rows of type ``schedule``; editing the schedule
*definition* is restricted to the linked target's owner and admins —
everyone else (including shared keepers) may only mark tasks complete.
"""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import false, or_, select
from sqlalchemy.orm import Session

from .models import ResourceShare, Reptile, Enclosure, Schedule, User

RESOURCE_TYPES = ("enclosure", "reptile", "feeder", "ha_sensor", "schedule")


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


def share_targets(
    db: Session,
    user: User,
    owner: User | None,
    existing: Iterable[ResourceShare] = (),
    is_admin: bool | None = None,
) -> list[User]:
    """Users a share dialog may still target for this resource.

    Excludes the owner, users already shared with, and the acting user —
    with one exception: when an admin manages a resource they don't own
    (someone else's, or unassigned), the admin is a legitimate share target
    too, so the resource doesn't stay locked to its current audience.

    ``existing`` is the resource's ResourceShare rows (callers that hold
    them pass them straight through). ``is_admin`` defaults to
    ``user.role == "admin"``.
    """
    if is_admin is None:
        is_admin = user.role == "admin"
    exclude = {owner.id} if owner is not None else set()
    exclude.update(s.shared_with_user_id for s in existing)
    # The acting user stays excluded unless they're an admin managing a
    # resource they don't own — then they may share it with themselves.
    if not (is_admin and (owner is None or owner.id != user.id)):
        exclude.add(user.id)
    return [
        u
        for u in db.scalars(select(User).order_by(User.display_name)).all()
        if u.id not in exclude
    ]


def owner_display_name(db: Session, user: User, resource) -> str | None:
    """Display name of the resource owner, or None if it has no owner."""
    if resource.owner_id is None:
        return None
    owner = db.get(User, resource.owner_id)
    if owner is None:
        return None
    return owner.display_name or owner.email


# ---------- Schedule scoping ----------
# Schedules have no owner_id of their own: ownership derives from the
# linked reptile/enclosure, and extra access comes from explicit
# ResourceShare rows of type "schedule".


def schedule_owner(db: Session, schedule: Schedule) -> User | None:
    """The owner of the schedule's linked target (its de facto owner)."""
    if schedule.target_type == "reptile":
        target = db.get(Reptile, schedule.target_id)
    elif schedule.target_type == "enclosure":
        target = db.get(Enclosure, schedule.target_id)
    else:
        target = None
    if target is None or target.owner_id is None:
        return None
    return db.get(User, target.owner_id)


def schedule_direct_share(
    db: Session, user: User, schedule_id: int
) -> str | None:
    """Permission of an explicit schedule share for ``user``, if any."""
    return db.scalar(
        select(ResourceShare.permission).where(
            ResourceShare.resource_type == "schedule",
            ResourceShare.resource_id == schedule_id,
            ResourceShare.shared_with_user_id == user.id,
        )
    )


def schedule_can_view(db: Session, user: User, schedule: Schedule) -> bool:
    """True if ``user`` may see ``schedule``: admins always; otherwise
    when the linked target is visible to them, or the schedule itself is
    explicitly shared with them."""
    if user.role == "admin":
        return True
    if schedule_direct_share(db, user, schedule.id) is not None:
        return True
    if schedule.target_type == "reptile":
        target = db.get(Reptile, schedule.target_id)
    elif schedule.target_type == "enclosure":
        target = db.get(Enclosure, schedule.target_id)
    else:
        return False
    return target is not None and can_view(db, user, target)


def schedule_can_manage_definition(
    db: Session, user: User, schedule: Schedule
) -> bool:
    """True if ``user`` may create/edit/delete/toggle the schedule
    definition itself: only the linked target's owner and admins.
    Everyone else (including shared keepers) may only mark tasks done."""
    if user.role == "admin":
        return True
    owner = schedule_owner(db, schedule)
    return owner is not None and owner.id == user.id


def schedule_visible_ids(
    db: Session, user: User, all_keepers: bool = False
) -> set[int] | None:
    """Ids of schedules visible to ``user``, or ``None`` = everything.

    ``None`` is returned only for admins with ``all_keepers``. Otherwise
    the union of: schedules whose linked target is visible to the user
    and schedules explicitly shared with them.
    """
    if user.role == "admin" and all_keepers:
        return None
    shared = set(
        db.scalars(
            select(ResourceShare.resource_id).where(
                ResourceShare.resource_type == "schedule",
                ResourceShare.shared_with_user_id == user.id,
            )
        ).all()
    )
    reptile_ids = visible_ids(db, user, Reptile, "reptile", all_keepers)
    enclosure_ids = visible_ids(db, user, Enclosure, "enclosure", all_keepers)
    clauses = []
    if reptile_ids is None:
        clauses.append(Schedule.target_type == "reptile")
    elif reptile_ids:
        clauses.append(
            (Schedule.target_type == "reptile")
            & Schedule.target_id.in_(reptile_ids)
        )
    if enclosure_ids is None:
        clauses.append(Schedule.target_type == "enclosure")
    elif enclosure_ids:
        clauses.append(
            (Schedule.target_type == "enclosure")
            & Schedule.target_id.in_(enclosure_ids)
        )
    ids = set(shared)
    if clauses:
        ids.update(db.scalars(select(Schedule.id).where(or_(*clauses))).all())
    return ids

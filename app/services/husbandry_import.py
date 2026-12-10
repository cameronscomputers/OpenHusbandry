"""Husbandry.Pro CSV import — preview + commit.

Three files from a Husbandry.Pro export:
  * Feeders  -> feeder_items / feeder_sizes / feeder_stock (existing skipped)
  * Animals  -> reptiles (existing names skipped)
  * Activity -> feedings (historical; logged without any stock deduction),
                events, weights, sheds

All rows are scoped to the importing user. Dates ("30 Nov, 2026" or ISO) are
anchored to local midnight and stored as UTC text, like everything else in
the app. Commit order: feeders -> animals -> activity, so activity feeder
references resolve against freshly imported stock.
"""
import csv
import io
import re
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (
    Event,
    FeederItem,
    FeederSize,
    FeederStock,
    Feeding,
    Reptile,
    Shed,
    Weight,
    utcnow,
)
from ..timeutil import local_tz

# Husbandry.Pro activity types and where they land in our schema.
ACTIVITY_MAP = {
    "feeding": "Feeding",
    "refused food": "Feeding (refused)",
    "skip feeding": "Health note",
    "water change": "Water change",
    "weight": "Weight",
    "cleaned": "Cleaning",
    "shed": "Shed",
}
_WEIGHT_RE = re.compile(r"Weight:\s*([\d.]+)\s*gm", re.I)
_FEEDER_RE = re.compile(r"Feeder Name:\s*(.+)", re.I)

# Generic / Standard CSV column names -> Husbandry.Pro header names. The
# custom/manual templates and the app's own exports use the plain names, so
# the importer accepts every supported format without separate code paths.
# Keys are global (applied to all three file types); each only collides with
# a column name used by the *other* file types if it is never used there.
_HEADER_ALIASES = {
    "species": "animal type",
    "birth date": "dob",
    "hatch date": "dob",
    "acquired date": "date acquired",
    "descriptor": "morph",  # Husbandry.Pro carries the morph in "Descriptor"
    "quantity": "qty",
    "date": "action date",
}


def _utc_text(local_dt: datetime) -> str:
    """Local-aware datetime -> the app's UTC text format (ms + Z)."""
    utc_dt = local_dt.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def parse_hp_date(value: str):
    """Parse '30 Nov, 2026' / '2026-03-29' / '05/01/2026' to UTC text, anchored
    to local midnight. Date-only values are all that Husbandry.Pro exports;
    MM/dd/yyyy matches the app's display format (re-importable exports)."""
    text = (value or "").strip()
    if not text:
        return None
    for fmt in ("%d %b, %Y", "%Y-%m-%d", "%d %b %Y", "%m/%d/%Y"):
        try:
            return _utc_text(datetime.strptime(text, fmt).replace(tzinfo=local_tz()))
        except ValueError:
            continue
    return None


def _read_csv(text: str) -> list[dict]:
    """Rows as {normalized header: stripped value} (header lowercased).

    Generic / Standard CSV column names are mapped to Husbandry.Pro header
    names so both formats parse through the same code paths.
    """
    rows = []
    for row in csv.DictReader(io.StringIO(text or "")):
        rows.append(
            {
                _HEADER_ALIASES.get(k.strip().lower(), k.strip().lower()): (v or "").strip()
                for k, v in row.items()
                if k is not None and k.strip()
            }
        )
    return rows


def _feeder_category(name: str) -> str:
    return "rodent" if re.search(r"rodent|mouse|rat", name, re.I) else "other"


def _parse_feeders(text: str) -> dict:
    """{item name: [{"size", "qty", "supplier", "description"}]}"""
    items: dict = {}
    for row in _read_csv(text):
        name, size = row.get("name", ""), row.get("size", "")
        if not name or not size:
            continue
        try:
            qty = max(0, int(float(row.get("qty") or 0)))
        except ValueError:
            qty = 0
        items.setdefault(name, []).append(
            {
                "size": size,
                "qty": qty,
                "supplier": row.get("supplier", ""),
                "description": row.get("description", ""),
            }
        )
    return items


def _parse_animals(text: str) -> list[dict]:
    out = []
    for row in _read_csv(text):
        name = row.get("animal name", "")
        if not name:
            continue
        sex = (row.get("sex") or "").strip().lower()[:1] or None
        if sex not in ("m", "f", "u", "x"):
            sex = None
        out.append(
            {
                "name": name,
                "species": row.get("animal type", "") or "Unknown species",
                "morph": row.get("morph", "").strip(),
                "sex": {"m": "male", "f": "female", "u": "unknown", "x": "unknown"}.get(
                    sex
                ),
                "hatch_date": parse_hp_date(row.get("dob", "")),
                "acquired_date": parse_hp_date(row.get("date acquired", "")),
                "location": row.get("location", ""),
                "status": (row.get("status") or "active").strip().lower(),
                "notes": row.get("notes", "") or None,
            }
        )
    return out


def _parse_activity(text: str) -> list[dict]:
    out = []
    for row in _read_csv(text):
        animal = row.get("animal", "")
        if " - " in animal:
            animal = animal.split(" - ")[0].strip()
        kind = (row.get("activity") or "").strip().lower()
        out.append(
            {
                "animal": animal,
                "kind": ACTIVITY_MAP.get(kind, kind or "unknown"),
                "values": (row.get("values") or "").strip(),
                "date": parse_hp_date(row.get("action date", "")),
                "notes": row.get("notes", "") or None,
            }
        )
    return out


def _known_names(db: Session, items: dict, animals: list[dict]) -> dict:
    """Existing DB names, used for skip-if-exists in preview and commit."""
    return {
        "reptiles": {r.name for r in db.scalars(select(Reptile)).all()},
        "items": {i.name for i in db.scalars(select(FeederItem)).all()},
    }


def preview(db: Session, feeders_text: str, animals_text: str, activity_text: str) -> dict:
    """Dry run: counts + warnings, nothing written."""
    items, animals, activity = _parse_feeders(feeders_text), _parse_animals(animals_text), _parse_activity(activity_text)
    known = _known_names(db, items, animals)
    new_items = [n for n in items if n not in known["items"]]
    new_animals = [a for a in animals if a["name"] not in known["reptiles"]]
    bad_date = [a for a in activity if not a["date"]]
    unknown_animals = {
        a["animal"] for a in activity if a["animal"] and a["animal"] not in known["reptiles"] and a["animal"] not in {x["name"] for x in new_animals}
    }
    # Feeder refs look like "FT Mouse - Hopper" (item name + size), so key
    # the resolvable set on the full pair — matching commit()'s size_id_by_name.
    known_sizes = {
        f"{i.name} - {s.name}"
        for i in db.scalars(select(FeederItem)).all()
        for s in db.scalars(select(FeederSize).where(FeederSize.feeder_item_id == i.id)).all()
    }
    incoming_sizes = {f"{n} - {s['size']}" for n, sizes in items.items() for s in sizes}
    unresolvable = set()
    for a in activity:
        m = _FEEDER_RE.search(a["values"])
        if m and m.group(1).strip() not in known_sizes | incoming_sizes:
            unresolvable.add(m.group(1).strip())
    return {
        "items_total": sum(len(v) for v in items.values()),
        "new_items": len(new_items),
        "skipped_items": len(items) - len(new_items),
        "animals_total": len(animals),
        "new_animals": len(new_animals),
        "skipped_animals": len(animals) - len(new_animals),
        "activity_total": len(activity),
        "by_kind": _count_kinds(activity),
        "unparsed_dates": len(bad_date),
        "unknown_animals": sorted(unknown_animals),
        "unresolvable_feeders": sorted(unresolvable),
    }


def _count_kinds(activity: list[dict]) -> dict:
    counts: dict = {}
    for a in activity:
        counts[a["kind"]] = counts.get(a["kind"], 0) + 1
    return dict(sorted(counts.items()))


def commit(db: Session, feeders_text: str, animals_text: str, activity_text: str, user_id: int) -> dict:
    """Write everything (skip-if-exists). One transaction; rollback on error."""
    items, animals, activity = _parse_feeders(feeders_text), _parse_animals(animals_text), _parse_activity(activity_text)
    known = _known_names(db, items, animals)
    stats = {"items": 0, "sizes": 0, "animals": 0, "activity": 0, "skipped": 0, "warnings": []}

    # 1. Feeders: item + sizes + stock. Existing items skipped wholesale.
    size_id_by_name: dict = {}
    for row in db.execute(
        select(FeederSize, FeederItem).join(FeederItem, FeederSize.feeder_item_id == FeederItem.id)
    ):
        size, item = row
        size_id_by_name[f"{item.name} - {size.name}"] = size.id
    for name, sizes in items.items():
        if name in known["items"]:
            stats["skipped"] += len(sizes)
            continue
        item = FeederItem(name=name, category=_feeder_category(name), owner_id=user_id)
        db.add(item)
        db.flush()
        for s in sizes:
            size = FeederSize(
                feeder_item_id=item.id,
                name=s["size"],
                supplier=s["supplier"] or None,
            )
            db.add(size)
            db.flush()
            db.add(FeederStock(feeder_size_id=size.id, quantity=s["qty"]))
            size_id_by_name[f"{name} - {s['size']}"] = size.id
            stats["sizes"] += 1
        stats["items"] += 1

    # 2. Animals.
    reptile_id_by_name = {r.name: r.id for r in db.scalars(select(Reptile)).all()}
    for a in animals:
        if a["name"] in known["reptiles"] or a["name"] in reptile_id_by_name:
            stats["skipped"] += 1
            continue
        if a["status"] not in ("active", "sold", "deceased"):
            a["status"] = "active"
        reptile = Reptile(
            name=a["name"],
            species=a["species"],
            morph=a["morph"] or None,
            sex=a["sex"],
            hatch_date=a["hatch_date"],
            acquired_date=a["acquired_date"],
            location=(a.get("location") or "").strip() or None,
            notes=a["notes"],
            status=a["status"],
            owner_id=user_id,
        )
        db.add(reptile)
        db.flush()
        reptile_id_by_name[a["name"]] = reptile.id
        stats["animals"] += 1

    # 3. Activity.
    for a in activity:
        reptile_id = reptile_id_by_name.get(a["animal"])
        if reptile_id is None:
            stats["skipped"] += 1
            stats["warnings"].append(f"Activity row for unknown animal “{a['animal']}”")
            continue
        if not a["date"]:
            stats["skipped"] += 1
            stats["warnings"].append(f"Activity row for “{a['animal']}” has an unparsable date")
            continue
        stats["activity"] += 1
        if a["kind"] in ("Feeding", "Feeding (refused)"):
            _import_feeding(db, a, reptile_id, size_id_by_name, user_id)
        elif a["kind"] == "Weight":
            _import_weight(db, a, reptile_id, user_id, stats)
        elif a["kind"] == "Shed":
            _import_shed(db, a, reptile_id, user_id)
        else:
            etype = {
                "Water change": "water_change",
                "Cleaning": "cleaning",
                "Health note": "health_note",
            }.get(a["kind"], "health_note")
            notes = a["notes"]
            if etype == "health_note" and a["kind"] == "Health note":
                notes = f"Skipped feeding. {a['notes']}".strip() if a["notes"] else "Skipped feeding"
            db.add(Event(reptile_id=reptile_id, event_type=etype, occurred_at=a["date"], notes=notes, user_id=user_id))

    db.commit()
    return stats


def _import_feeding(db, a, reptile_id, size_id_by_name, user_id):
    # Historical feedings are logged as-is: no stock deduction, no stock
    # movement, no low-stock alerts — the export predates this stock, so
    # subtracting from today's count would be wrong.
    accepted = "refused" if a["kind"] == "Feeding (refused)" else "accepted"
    m = _FEEDER_RE.search(a["values"])
    ref = m.group(1).strip() if m else None
    size_id = size_id_by_name.get(ref) if ref else None
    notes = a["notes"]
    if ref is not None and size_id is None:
        # Unmatched feeder (absent from the feeders CSV and existing stock):
        # keep the label in the notes so nothing is silently lost.
        notes = f"Feeder: {ref}. {notes}".strip() if notes else f"Feeder: {ref}"
    db.add(
        Feeding(
            reptile_id=reptile_id,
            feeder_size_id=size_id,
            count=1,
            accepted=accepted,
            fed_at=a["date"],
            notes=notes,
            user_id=user_id,
        )
    )


def _import_weight(db, a, reptile_id, user_id, stats):
    m = _WEIGHT_RE.search(a["values"])
    if not m:
        stats["warnings"].append(f"Weight row for “{a['animal']}” has no parseable value")
        return
    try:
        grams = float(m.group(1))
    except ValueError:
        grams = 0
    if grams <= 0:
        return
    # (reptile_id, weighed_at) is unique — skip duplicates. A pre-check (with
    # autoflush) covers both DB rows and rows added earlier in this import;
    # never roll back the shared transaction from a per-row helper.
    exists = db.scalar(
        select(Weight.id).where(Weight.reptile_id == reptile_id, Weight.weighed_at == a["date"])
    )
    if exists is not None:
        stats["warnings"].append(f"Duplicate weighing for “{a['animal']}” on {a['date'][:10]} skipped")
        return
    db.add(Weight(reptile_id=reptile_id, grams=grams, weighed_at=a["date"], notes=a["notes"], user_id=user_id))


def _import_shed(db, a, reptile_id, user_id):
    notes = a["notes"] or ""
    incomplete = "incomplete" in notes.lower()
    event = Event(
        reptile_id=reptile_id,
        event_type="shed_incomplete" if incomplete else "shed_complete",
        occurred_at=a["date"],
        notes=notes or None,
        user_id=user_id,
    )
    db.add(event)
    db.flush()
    db.add(Shed(quality="incomplete" if incomplete else "complete", event=event))

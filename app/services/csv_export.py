"""CSV template builder + scoped CSV/ZIP exporter (admin and keeper).

``build_template_csv`` renders a downloadable import template (header row
plus one sample row) for a source service (Husbandry.Pro or Generic) and a
data type (reptile / feeder / activity). ``export_scoped_csv`` renders the
database as CSV limited to what the viewer may see (owner + shares, or
everything for an admin with All Keepers on); ``data_type="all"`` bundles
the three CSVs plus a manifest into a ZIP. Dates render as ``MM/dd/yyyy``:
date-only values use ``format_local_date`` (no tz shift), stored UTC
timestamps convert to the viewer's local date.
"""
import csv
import io
import zipfile

from sqlalchemy import select

from ..models import Event, FeederItem, Feeding, Reptile, Weight
from ..scoping import visible_ids
from ..timeutil import format_local_date

SERVICES = ("husbandry_pro", "generic")
DATA_TYPES = ("reptile", "feeder", "activity", "all")

# (service, data_type) -> (header, sample row). The generic column names are
# accepted by husbandry_import via its header-alias map.
TEMPLATES = {
    ("husbandry_pro", "reptile"): (
        ["animal name", "animal type", "sex", "descriptor", "dob", "date acquired", "location", "status", "notes"],
        ["Zed", "Leopard Gecko", "unknown", "Albino", "03/15/2024", "04/01/2024", "Main Room", "active", "Sample row - edit or delete"],
    ),
    ("husbandry_pro", "feeder"): (
        ["name", "size", "qty", "supplier", "description"],
        ["FT Mouse", "Hopper", "10", "Local supplier", "Sample row - edit or delete"],
    ),
    ("husbandry_pro", "activity"): (
        ["animal", "activity", "values", "action date", "notes"],
        ["Zed", "feeding", "Feeder Name: FT Mouse - Hopper", "05/01/2026", "Sample row - edit or delete"],
    ),
    ("generic", "reptile"): (
        ["animal name", "species", "morph", "sex", "hatch date", "acquired date", "location", "status", "notes"],
        ["Zed", "Leopard Gecko", "Albino", "unknown", "03/15/2024", "04/01/2024", "Main Room", "active", "Sample row - edit or delete"],
    ),
    ("generic", "feeder"): (
        ["name", "size", "quantity", "supplier", "description"],
        ["FT Mouse", "Hopper", "10", "Local supplier", "Sample row - edit or delete"],
    ),
    ("generic", "activity"): (
        ["animal", "activity", "values", "date", "notes"],
        ["Zed", "feeding", "Feeder Name: FT Mouse - Hopper", "05/01/2026", "Sample row - edit or delete"],
    ),
}


def _to_csv(header, rows) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    writer.writerows(rows)
    return buf.getvalue()


def build_template_csv(service: str, data_type: str) -> str:
    """Header + one sample row for the requested template, as CSV text."""
    header, sample = TEMPLATES[(service, data_type)]
    return _to_csv(header, [sample])


def _local_date(utc_text) -> str:
    """Date part of a stored timestamp (UTC text) as ``MM/dd/yyyy``."""
    return format_local_date((utc_text or "")[:10])


def _visible_rows(db, user, model, resource_type, all_keepers, query) -> list:
    """``query``'s rows, filtered to the viewer's visible ids (None = all)."""
    rows = db.scalars(query).all()
    visible = visible_ids(db, user, model, resource_type, all_keepers)
    return rows if visible is None else [r for r in rows if r.id in visible]


def _reptile_csv(db, user, all_keepers: bool) -> str:
    rows = [
        [r.name, r.species, r.morph or "", r.sex or "",
         _local_date(r.hatch_date), _local_date(r.acquired_date), r.location or "",
         r.status or "", r.notes or ""]
        for r in _visible_rows(db, user, Reptile, "reptile", all_keepers, select(Reptile).order_by(Reptile.name))
    ]
    # Custom/manual header set (not Husbandry.Pro's): the importer's alias
    # map accepts these names, so the export is directly re-importable.
    return _to_csv(
        ["animal name", "species", "morph", "sex", "hatch date", "acquired date", "location", "status", "notes"],
        rows,
    )


def _feeder_csv(db, user, all_keepers: bool) -> str:
    rows = []
    for item in _visible_rows(db, user, FeederItem, "feeder", all_keepers, select(FeederItem).order_by(FeederItem.name)):
        for size in sorted(item.sizes, key=lambda s: (s.sort_order, s.name)):
            stock = size.stock
            rows.append([item.name, item.category, size.name, stock.quantity if stock else 0,
                         size.supplier or "", size.last_restocked_at and _local_date(size.last_restocked_at),
                         stock.low_stock_at if stock else ""])
    return _to_csv(["name", "category", "size", "quantity", "supplier", "last restocked", "low stock at"], rows)


def _activity_csv(db, user, all_keepers: bool) -> str:
    allowed = {r.id for r in _visible_rows(db, user, Reptile, "reptile", all_keepers, select(Reptile))}
    rows = []
    add = lambda animal, activity, values, when, notes: rows.append(
        [animal, activity, values, _local_date(when), notes or ""])
    for f in db.scalars(select(Feeding).order_by(Feeding.fed_at)).all():
        if f.reptile_id not in allowed:
            continue
        size = f.feeder_size
        ref = f"Feeder Name: {size.item.name} - {size.name}" if size else ""
        add(f.reptile.name, "refused food" if f.accepted == "refused" else "feeding", ref, f.fed_at, f.notes)
    for w in db.scalars(select(Weight).order_by(Weight.weighed_at)).all():
        if w.reptile_id not in allowed:
            continue
        add(w.reptile.name, "weight", f"Weight: {w.grams:g} gm", w.weighed_at, w.notes)
    for e in db.scalars(select(Event).order_by(Event.occurred_at)).all():
        if e.reptile_id not in allowed:
            continue
        # Emit Husbandry.Pro's activity kinds so the file re-imports through
        # ACTIVITY_MAP; shed quality rides in notes, where _import_shed reads it.
        if e.event_type in ("shed_complete", "shed_incomplete"):
            quality = e.shed.quality if e.shed else ("incomplete" if e.event_type == "shed_incomplete" else "complete")
            add(e.reptile.name, "shed", "", e.occurred_at, f"Shed Quality: {quality}. {e.notes}".strip())
        elif e.event_type == "water_change":
            add(e.reptile.name, "water change", "", e.occurred_at, e.notes)
        elif e.event_type == "cleaning":
            add(e.reptile.name, "cleaned", "", e.occurred_at, e.notes)
        else:
            add(e.reptile.name, e.event_type, "", e.occurred_at, e.notes)
    rows.sort(key=lambda r: r[3])
    return _to_csv(["animal", "activity", "values", "action date", "notes"], rows)


def export_scoped_csv(db, user, data_type: str, fmt: str, all_keepers: bool):
    """Scoped export. Returns ``(content, filename, media_type)``.

    ``data_type``: "reptile" | "feeder" | "activity" | "all".
    ``fmt``: "csv" (single file) or "zip". "all" is always a ZIP bundle.
    """
    builders = {"reptile": _reptile_csv, "feeder": _feeder_csv, "activity": _activity_csv}
    if data_type in builders:
        csv_text = builders[data_type](db, user, all_keepers)
        if fmt == "zip":
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr(f"{data_type}.csv", csv_text)
            return buf.getvalue(), f"keeper-{data_type}.zip", "application/zip"
        return csv_text, f"keeper-{data_type}.csv", "text/csv"

    # data_type == "all": ZIP of the three CSVs + a manifest.
    parts = {k: b(db, user, all_keepers) for k, b in builders.items()}
    manifest = "OpenHusbandry export\n" + "".join(
        f"{name}.csv - {parts[name].count(chr(10)) - 1} row(s)\n" for name in builders
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in ("reptile", "feeder", "activity"):
            z.writestr(f"{name}.csv", parts[name])
        z.writestr("manifest.txt", manifest)
    return buf.getvalue(), "keeper-export.zip", "application/zip"

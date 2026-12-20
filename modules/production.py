"""Phase 4 - Production Management.

A production batch turns raw materials into finished paint, following the
product's active formulation.

Workflow and statuses
  DRAFT        created; requirements calculated from the formulation; editable
  PLANNED      confirmed plan; still editable
  IN_PROGRESS  started. Starting checks that every material has enough *free*
               stock (stock not already committed to other batches in progress)
  COMPLETED    finished: the confirmed actual consumption is deducted from raw
               material stock and the packs produced are added to finished goods.
               Instead of packs, the quantity produced may be recorded alone: the
               paint is then packed into buckets later (modules/packaging.py)
  CANCELLED    stopped. A batch in progress may be cancelled with the
               materials it really used written off (deducted); otherwise no
               stock changes

Stock is never deducted when a batch is created, planned or started - only
when actual consumption is confirmed by completing (or writing off) the batch.
All of it happens in one database transaction on locked rows: the batch row
first, then the material rows in id order. A second "complete" request finds
the batch already COMPLETED and is refused, and a unique key on the movement
history (batch, material, movement type) makes a double deduction impossible
even then.
"""
import re
from datetime import date, datetime
from decimal import Decimal

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from database.db import execute, query_all, query_one, transaction
from modules import costs, formulations, inventory, passports, products, quality
from modules.catalog_common import (
    MAX_QUANTITY,
    QUANTITY_PLACES,
    STATUS_ACTIVE,
    UNIT_CHOICES,
    UNITS,
    VOLUME,
    CatalogError,
    Validator,
    compatible,
    convert,
    dimension,
    fmt_quantity,
    like_pattern,
    normalize_unit,
    owner_id,
    parse_number,
    round_quantity,
    search_text,
)
from modules.role_management import ROLE_MANUFACTURER, role_required

production_bp = Blueprint("production", __name__, url_prefix="/manufacturer/production")

DRAFT, PLANNED, IN_PROGRESS = "DRAFT", "PLANNED", "IN_PROGRESS"
COMPLETED, CANCELLED = "COMPLETED", "CANCELLED"
STATUSES = (DRAFT, PLANNED, IN_PROGRESS, COMPLETED, CANCELLED)
STATUS_LABELS = {
    DRAFT: "Draft", PLANNED: "Planned", IN_PROGRESS: "In progress",
    COMPLETED: "Completed", CANCELLED: "Cancelled",
}
EDITABLE = (DRAFT, PLANNED)
EVENT_LABELS = {
    "CREATED": ("Batch created", "plus-circle"),
    "UPDATED": ("Batch plan edited", "pencil"),
    "PLANNED": ("Batch planned", "calendar-check"),
    "STARTED": ("Production started", "play-circle"),
    "PROGRESS": ("Progress updated", "bar-chart-steps"),
    "CONSUMPTION_RECORDED": ("Actual consumption recorded", "clipboard-data"),
    "COMPLETED": ("Production completed", "check-circle"),
    "CANCELLED": ("Batch cancelled", "x-circle"),
    "EXPENSE_ADDED": ("Expense recorded", "currency-rupee"),
    "EXPENSE_REMOVED": ("Expense removed", "currency-rupee"),
}
MAX_PACKS = 10_000_000
NOTE_MAX = 500
_PACK_SIZE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)\s*$")


def batch_code(manufacturer_id, number):
    """Unique batch ID, e.g. PB-007-00012 (manufacturer 7, its 12th batch)."""
    return f"PB-{manufacturer_id:03d}-{number:05d}"


def _as_int(value):
    text = str(value if value is not None else "").strip()
    return int(text) if text.isdigit() and len(text) < 10 else None


def _parse_date(value):
    text = str(value or "").strip()
    if not text:
        return None, None
    try:
        return date.fromisoformat(text), None
    except ValueError:
        return None, "Enter the date as YYYY-MM-DD."


# --- Validation ---------------------------------------------------------------------
def validate_batch(source, manufacturer_id):
    """Product, active formulation, planned quantity and unit of a new or edited batch."""
    v = Validator(source)
    product = formulation = None
    product_id = _as_int(source.get("product_id"))
    if product_id:
        product = products.get_product(manufacturer_id, product_id)
    if product is None:
        v.error("product_id", "Choose one of your products.")
    elif product["status"] != STATUS_ACTIVE:
        v.error("product_id", "This product is inactive. Activate it before planning production.")

    formulation_id = _as_int(source.get("formulation_id"))
    if formulation_id:
        formulation = formulations.get_formulation(manufacturer_id, formulation_id)
    if formulation is None:
        v.error("formulation_id", "Choose one of your formulations.")
    elif product is not None and formulation["product_id"] != product["id"]:
        v.error("formulation_id", "This formulation belongs to a different product.")
    elif formulation["status"] != STATUS_ACTIVE:
        v.error("formulation_id",
                "Only the active formulation version of a product can be used for production.")

    v.quantity("planned_quantity", "Planned production quantity", positive=True)
    raw_unit = v.raw("unit") or (product["unit"] if product else "")
    unit = normalize_unit(raw_unit)
    if unit is None:
        v.error("unit", "Unit must be one of: kg, g, L, ml, pcs.")
    elif formulation is not None and not compatible(unit, formulation["batch_unit"]):
        v.error("unit", f"This formulation is measured in {formulation['batch_unit']}; "
                        f"{unit} is not a compatible unit.")
    start, problem = _parse_date(source.get("planned_start_date"))
    if problem:
        v.error("planned_start_date", problem)
    v.text("notes", "Production notes", 2000, required=False)
    v.data.update(product_id=product_id, formulation_id=formulation_id, unit=unit,
                  planned_start_date=start, product=product, formulation=formulation)
    return v


def parse_consumption(entries, lines):
    """Actual consumption figures: ``entries`` maps raw_material_id -> value.

    Blank values are skipped. Returns ({material_id: Decimal}, errors) with
    errors keyed ``actual_<material_id>``.
    """
    known = {line["raw_material_id"]: line for line in lines}
    values, errors = {}, {}
    for material_id, raw in entries.items():
        line = known.get(material_id)
        key = f"actual_{material_id}"
        if line is None:
            errors[key] = "This raw material is not part of the batch."
            continue
        quantity, problem = parse_number(
            raw, f"Actual {line['material_name']} used", places=QUANTITY_PLACES,
            maximum=MAX_QUANTITY, required=False,
        )
        if problem:
            errors[key] = problem
        elif quantity is not None:
            values[material_id] = quantity
    return values, errors


def parse_packaging(entries, product, batch_unit):
    """Packs produced: [{"pack_size": "20 L", "packs": 10}, ...].

    Each size must be one of the product's packaging sizes. Returns
    (lots, total quantity in the batch unit); raises CatalogError otherwise.
    """
    allowed = [s for s in (product["packaging_sizes"] or "").split(", ") if s]
    lots, seen = [], set()
    for entry in entries:
        size_text = str(entry.get("pack_size") or "").strip()
        packs_raw = entry.get("packs")
        if packs_raw is None or (isinstance(packs_raw, str) and packs_raw.strip() in ("", "0")):
            continue  # a pack size left empty on the form
        match = _PACK_SIZE.match(size_text)
        unit = normalize_unit(match.group(2)) if match else None
        size = f"{fmt_quantity(Decimal(match.group(1)))} {unit}" if unit else size_text
        if size not in allowed:
            raise CatalogError(
                f"'{size_text or '(blank)'}' is not a packaging size of {product['product_name']}. "
                f"Choose one of: {', '.join(allowed)}.",
                field="packaging", http_status=400,
            )
        if size in seen:
            raise CatalogError(f"Pack size {size} is listed twice.", field="packaging",
                               http_status=400)
        seen.add(size)
        packs = packs_raw if isinstance(packs_raw, int) and not isinstance(packs_raw, bool) \
            else _as_int(packs_raw)
        if not packs or packs <= 0 or packs > MAX_PACKS:
            raise CatalogError(f"Enter a whole number of {size} packs above zero.",
                               field="packaging", http_status=400)
        pack_quantity = Decimal(match.group(1))
        lots.append({"pack_size": size, "pack_quantity": pack_quantity, "pack_unit": unit,
                     "packs": packs})
    if not lots:
        raise CatalogError("Enter the number of packs produced for at least one pack size.",
                           field="packaging", http_status=400)
    total = round_quantity(sum(
        (convert(lot["pack_quantity"] * lot["packs"], lot["pack_unit"], batch_unit) for lot in lots),
        Decimal("0"),
    ))
    if total > MAX_QUANTITY:
        raise CatalogError("The quantity produced is too large.", field="packaging", http_status=400)
    return lots, total


# --- Data access --------------------------------------------------------------------
BATCH_COLUMNS = (
    "b.*, p.product_name, p.product_code, p.unit AS product_unit, p.packaging_sizes, "
    "f.formulation_name, f.version_number, f.batch_quantity AS formulation_batch_quantity, "
    "f.batch_unit AS formulation_batch_unit, f.status AS formulation_status, "
    "uc.full_name AS created_by_name, ud.full_name AS completed_by_name"
)
BATCH_FROM = (
    "FROM production_batches b JOIN products p ON p.id = b.product_id "
    "JOIN formulations f ON f.id = b.formulation_id "
    "LEFT JOIN users uc ON uc.id = b.created_by LEFT JOIN users ud ON ud.id = b.completed_by"
)


def _decorate(batch):
    if batch is None:
        return None
    batch["status_label"] = STATUS_LABELS[batch["status"]]
    batch["yield_percent"] = None
    if batch["actual_quantity"] is not None and batch["status"] == COMPLETED:
        batch["yield_percent"] = (
            Decimal(batch["actual_quantity"]) * 100 / Decimal(batch["planned_quantity"])
        ).quantize(Decimal("0.1"))
    batch["partial"] = batch["yield_percent"] is not None and batch["yield_percent"] < 100
    return batch


def get_batch(manufacturer_id, batch_id):
    return _decorate(query_one(
        f"SELECT {BATCH_COLUMNS} {BATCH_FROM} WHERE b.id = %s AND b.manufacturer_id = %s",
        (batch_id, manufacturer_id),
    ))


def list_batches(manufacturer_id, q="", status="", product_id=None, final_only=False,
                 statuses=None, limit=None):
    sql = (f"SELECT {BATCH_COLUMNS}, c.total_cost, c.cost_per_unit {BATCH_FROM} "
           "LEFT JOIN production_costs c ON c.batch_id = b.id WHERE b.manufacturer_id = %s")
    params = [manufacturer_id]
    if q:
        sql += " AND (b.batch_code LIKE %s OR p.product_name LIKE %s OR p.product_code LIKE %s)"
        params.extend([like_pattern(q)] * 3)
    if status in STATUSES:
        sql += " AND b.status = %s"
        params.append(status)
    if statuses:
        sql += f" AND b.status IN ({', '.join(['%s'] * len(statuses))})"
        params.extend(statuses)
    if final_only:
        sql += " AND b.status IN ('COMPLETED', 'CANCELLED')"
    if product_id:
        sql += " AND b.product_id = %s"
        params.append(product_id)
    sql += " ORDER BY b.id DESC"
    if limit:
        sql += " LIMIT %s"
        params.append(limit)
    return [_decorate(row) for row in query_all(sql, params)]


def consumption_lines(batch_id):
    return query_all(
        "SELECT c.*, m.material_name, m.material_code, m.current_stock, m.unit AS material_unit, "
        "m.status AS material_status FROM production_consumption c "
        "JOIN raw_materials m ON m.id = c.raw_material_id WHERE c.batch_id = %s ORDER BY c.line_no",
        (batch_id,),
    )


def committed_by_material(manufacturer_id, exclude_batch_id=None, lock=False):
    """Planned quantities of batches in progress, per material (in stock units).

    With ``lock`` the rows are read with FOR SHARE, which returns the latest
    committed data inside a transaction (not an older snapshot).
    """
    rows = query_all(
        "SELECT c.raw_material_id, SUM(c.planned_quantity) AS committed "
        "FROM production_consumption c JOIN production_batches b ON b.id = c.batch_id "
        "WHERE b.manufacturer_id = %s AND b.status = 'IN_PROGRESS' AND b.id <> %s "
        "GROUP BY c.raw_material_id" + (" FOR SHARE" if lock else ""),
        (manufacturer_id, exclude_batch_id or 0),
    )
    return {r["raw_material_id"]: Decimal(r["committed"]) for r in rows}


def requirements(manufacturer_id, formulation, quantity, unit, exclude_batch_id=None):
    """Raw materials needed for ``quantity`` ``unit`` and whether stock suffices.

    ``free`` = current stock minus what batches in progress have committed.
    """
    items = formulations.get_items(formulation["id"])
    result = formulations.scale(formulation, items, quantity, unit)
    committed = committed_by_material(manufacturer_id, exclude_batch_id)
    for line in result["lines"]:
        line["committed"] = committed.get(line["raw_material_id"], Decimal("0"))
        line["free"] = max(line["available_stock"] - line["committed"], Decimal("0"))
        line["shortage"] = max(line["required_in_stock_unit"] - line["free"], Decimal("0"))
        line["sufficient"] = line["shortage"] == 0
    result["all_sufficient"] = all(line["sufficient"] for line in result["lines"])
    return result


def events(batch_id):
    rows = query_all(
        "SELECT e.*, u.full_name AS performed_by_name FROM production_events e "
        "LEFT JOIN users u ON u.id = e.performed_by WHERE e.batch_id = %s "
        "ORDER BY e.created_at, e.id",
        (batch_id,),
    )
    for row in rows:
        row["label"], row["icon"] = EVENT_LABELS[row["event_type"]]
    return rows


def _event(manufacturer_id, batch_id, user_id, event_type, note=None, progress=None):
    execute(
        "INSERT INTO production_events (batch_id, manufacturer_id, event_type, progress_percent, "
        "note, performed_by) VALUES (%s, %s, %s, %s, %s, %s)",
        (batch_id, manufacturer_id, event_type, progress, note[:NOTE_MAX] if note else None,
         user_id),
    )


def _lock_batch(manufacturer_id, batch_id):
    batch = query_one(
        "SELECT * FROM production_batches WHERE id = %s AND manufacturer_id = %s FOR UPDATE",
        (batch_id, manufacturer_id),
    )
    if batch is None:
        raise CatalogError("Production batch not found.", http_status=404)
    return batch


def _write_requirements(manufacturer_id, batch_id, data):
    formulation = data["formulation"]
    items = formulations.get_items(formulation["id"])
    scaled = formulations.scale(formulation, items, data["planned_quantity"], data["unit"])
    for line_no, (item, line) in enumerate(zip(items, scaled["lines"]), start=1):
        execute(
            "INSERT INTO production_consumption (batch_id, manufacturer_id, raw_material_id, "
            "line_no, formula_quantity, formula_unit, planned_quantity, unit) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (batch_id, manufacturer_id, item["raw_material_id"], line_no, item["quantity"],
             item["unit"], line["required_in_stock_unit"], line["stock_unit"]),
        )


# --- Workflow -----------------------------------------------------------------------
def create_batch(manufacturer_id, user_id, data, status=DRAFT):
    """Create a DRAFT or PLANNED batch with its planned requirements. No stock moves."""
    if status not in EDITABLE:
        raise ValueError("A new batch is a draft or planned.")
    with transaction():
        # Serialise batch numbering per manufacturer.
        query_one("SELECT id FROM users WHERE id = %s FOR UPDATE", (manufacturer_id,))
        number = query_one(
            "SELECT COALESCE(MAX(batch_number), 0) + 1 AS n FROM production_batches "
            "WHERE manufacturer_id = %s", (manufacturer_id,),
        )["n"]
        code = batch_code(manufacturer_id, number)
        _, batch_id = execute(
            "INSERT INTO production_batches (manufacturer_id, batch_number, batch_code, product_id, "
            "formulation_id, planned_quantity, unit, status, planned_start_date, notes, created_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (manufacturer_id, number, code, data["product_id"], data["formulation_id"],
             data["planned_quantity"], data["unit"], status, data["planned_start_date"],
             data["notes"], user_id),
        )
        _write_requirements(manufacturer_id, batch_id, data)
        _event(manufacturer_id, batch_id, user_id, "CREATED",
               f"{fmt_quantity(data['planned_quantity'])} {data['unit']} planned")
        if status == PLANNED:
            _event(manufacturer_id, batch_id, user_id, "PLANNED")
    return batch_id


def update_batch(manufacturer_id, user_id, batch_id, data):
    with transaction():
        batch = _lock_batch(manufacturer_id, batch_id)
        if batch["status"] not in EDITABLE:
            raise CatalogError("Only draft or planned batches can be edited.")
        execute(
            "UPDATE production_batches SET product_id = %s, formulation_id = %s, "
            "planned_quantity = %s, unit = %s, planned_start_date = %s, notes = %s WHERE id = %s",
            (data["product_id"], data["formulation_id"], data["planned_quantity"], data["unit"],
             data["planned_start_date"], data["notes"], batch_id),
        )
        execute("DELETE FROM production_consumption WHERE batch_id = %s", (batch_id,))
        _write_requirements(manufacturer_id, batch_id, data)
        _event(manufacturer_id, batch_id, user_id, "UPDATED",
               f"{fmt_quantity(data['planned_quantity'])} {data['unit']} planned")


def plan_batch(manufacturer_id, user_id, batch_id):
    with transaction():
        batch = _lock_batch(manufacturer_id, batch_id)
        if batch["status"] != DRAFT:
            raise CatalogError(f"Only a draft batch can be planned; this one is "
                               f"{STATUS_LABELS[batch['status']].lower()}.")
        execute("UPDATE production_batches SET status = %s WHERE id = %s", (PLANNED, batch_id))
        _event(manufacturer_id, batch_id, user_id, "PLANNED")


def _shortage_message(prefix, shortages):
    return prefix + "; ".join(
        f"{s['name']}: {fmt_quantity(s['needed'])} {s['unit']} needed, "
        f"{fmt_quantity(s['free'])} {s['unit']} available" for s in shortages
    ) + "."


def start_batch(manufacturer_id, user_id, batch_id):
    """Begin production after checking free stock of every material."""
    with transaction():
        batch = _lock_batch(manufacturer_id, batch_id)
        if batch["status"] not in EDITABLE:
            raise CatalogError(f"This batch cannot be started: it is "
                               f"{STATUS_LABELS[batch['status']].lower()}.")
        lines = consumption_lines(batch_id)
        materials = inventory.lock_materials(manufacturer_id, [l["raw_material_id"] for l in lines])
        committed = committed_by_material(manufacturer_id, batch_id, lock=True)
        shortages = []
        for line in lines:
            material = materials[line["raw_material_id"]]
            free = Decimal(material["current_stock"]) - committed.get(material["id"], Decimal("0"))
            if Decimal(line["planned_quantity"]) > free:
                shortages.append({"name": material["material_name"], "unit": material["unit"],
                                  "needed": line["planned_quantity"], "free": max(free, 0)})
        if shortages:
            raise CatalogError(_shortage_message(
                "Not enough raw material stock to start this batch: ", shortages), field="stock")
        execute(
            "UPDATE production_batches SET status = %s, started_at = NOW(), progress_percent = 0 "
            "WHERE id = %s", (IN_PROGRESS, batch_id),
        )
        _event(manufacturer_id, batch_id, user_id, "STARTED", progress=0)


def update_progress(manufacturer_id, user_id, batch_id, progress, note=None):
    if isinstance(progress, bool) or not isinstance(progress, int) or not 0 <= progress <= 100:
        raise CatalogError("Progress must be a whole number from 0 to 100.", field="progress",
                           http_status=400)
    with transaction():
        batch = _lock_batch(manufacturer_id, batch_id)
        if batch["status"] != IN_PROGRESS:
            raise CatalogError("Progress can be updated only while production is in progress.")
        execute("UPDATE production_batches SET progress_percent = %s WHERE id = %s",
                (progress, batch_id))
        _event(manufacturer_id, batch_id, user_id, "PROGRESS", note, progress)


def _apply_consumption(manufacturer_id, user_id, batch_id, values):
    for material_id, quantity in values.items():
        execute(
            "UPDATE production_consumption SET actual_quantity = %s, recorded_by = %s, "
            "recorded_at = NOW() WHERE batch_id = %s AND raw_material_id = %s",
            (quantity, user_id, batch_id, material_id),
        )


def record_consumption(manufacturer_id, user_id, batch_id, values):
    """Save actual consumption figures. Nothing is deducted until completion."""
    with transaction():
        batch = _lock_batch(manufacturer_id, batch_id)
        if batch["status"] != IN_PROGRESS:
            raise CatalogError("Consumption can be recorded only while production is in progress.")
        if not values:
            raise CatalogError("Enter the actual quantity used for at least one material.",
                               field="consumption", http_status=400)
        _apply_consumption(manufacturer_id, user_id, batch_id, values)
        _event(manufacturer_id, batch_id, user_id, "CONSUMPTION_RECORDED",
               f"{len(values)} material{'s' if len(values) != 1 else ''}")


def _deduct(manufacturer_id, user_id, batch, lines):
    """Deduct the actual consumption of every line from stock (inside a transaction)."""
    materials = inventory.lock_materials(manufacturer_id, [l["raw_material_id"] for l in lines])
    shortages = []
    for line in lines:
        material = materials[line["raw_material_id"]]
        if (line["actual_quantity"] or 0) > material["current_stock"]:
            shortages.append({"name": material["material_name"], "unit": material["unit"],
                              "needed": line["actual_quantity"], "free": material["current_stock"]})
    if shortages:
        raise CatalogError(_shortage_message(
            "Not enough stock for the recorded consumption: ", shortages), field="stock")
    for line in lines:
        material = materials[line["raw_material_id"]]
        actual = Decimal(line["actual_quantity"] or 0)
        if actual > 0:
            inventory.change_material_stock(
                manufacturer_id, user_id, material, -actual, "PRODUCTION_CONSUMPTION",
                batch_id=batch["id"], reason=f"Batch {batch['batch_code']}",
            )
        execute(
            "UPDATE production_consumption SET actual_quantity = %s, unit_price = %s, "
            "material_cost = %s, deducted_at = NOW() WHERE id = %s",
            (actual, material["unit_price"], costs.material_cost(actual, material["unit_price"]),
             line["id"]),
        )


def parse_produced(value, unit):
    """The quantity produced, entered without packs (paint packed later)."""
    amount, problem = parse_number(value, "Quantity produced", places=QUANTITY_PLACES,
                                   maximum=MAX_QUANTITY, positive=True)
    if problem:
        raise CatalogError(problem, field="packaging", http_status=400)
    return round_quantity(amount)


def complete_batch(manufacturer_id, user_id, batch_id, packaging, note=None, consumption=None,
                   produced=None, buckets=None):
    """Finish production: deduct the confirmed consumption once, add the packs
    produced to finished goods and record the batch cost. All or nothing.

    ``produced`` (instead of packs) records the total quantity made. ``buckets``
    ({1: n, 2: n, 4: n, 10: n, 20: n}, optional, with ``produced``) fills empty
    buckets at once: their total capacity may not exceed ``produced``, the bucket
    stock is checked and deducted, and any paint left over stays unpacked (shown in
    finished paint stock) for the Packaging module. If any check fails, the batch
    is not completed."""
    from modules import packaging as bucket_packaging

    if bucket_packaging.has_buckets(buckets) and produced in (None, ""):
        raise CatalogError("Enter the total quantity produced before choosing buckets.",
                           field="packaging", http_status=400)
    with transaction():
        batch = _lock_batch(manufacturer_id, batch_id)
        if batch["status"] == COMPLETED:
            raise CatalogError("This batch has already been completed. Its materials were "
                               "deducted once and are not deducted again.")
        if batch["status"] != IN_PROGRESS:
            raise CatalogError("Only a batch in progress can be completed. Start production first.")
        if consumption:
            _apply_consumption(manufacturer_id, user_id, batch_id, consumption)
        lines = consumption_lines(batch_id)
        missing = [l["material_name"] for l in lines if l["actual_quantity"] is None]
        if missing:
            raise CatalogError("Record the actual quantity used of every raw material before "
                               f"completing: {', '.join(missing)}.", field="consumption",
                               http_status=400)
        product = query_one("SELECT product_name, category, paint_type, packaging_sizes, "
                            "shelf_life_months FROM products WHERE id = %s", (batch["product_id"],))
        has_packs = any(str(p.get("packs") or "").strip() not in ("", "0")
                        for p in packaging or [] if isinstance(p, dict))
        if produced not in (None, "") and has_packs:
            raise CatalogError("Enter either the packs filled or the quantity produced to pack "
                               "later, not both.", field="packaging", http_status=400)
        if produced not in (None, ""):
            lots, produced = [], parse_produced(produced, batch["unit"])
        else:
            lots, produced = parse_packaging(packaging or [], product, batch["unit"])

        _deduct(manufacturer_id, user_id, batch, lines)
        for lot in lots:
            _, lot_id = execute(
                "INSERT INTO finished_goods_inventory (manufacturer_id, product_id, batch_id, "
                "pack_size, pack_quantity, pack_unit, quantity_produced, quantity_available, "
                "manufactured_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())",
                (manufacturer_id, batch["product_id"], batch_id, lot["pack_size"],
                 lot["pack_quantity"], lot["pack_unit"], lot["packs"], lot["packs"]),
            )
            inventory.record_movement(
                manufacturer_id, user_id, inventory.FINISHED_GOOD, "PRODUCTION_OUTPUT",
                lot["packs"], lot["packs"], inventory.PACK_UNIT, finished_good_id=lot_id,
                batch_id=batch_id, reason=f"Batch {batch['batch_code']}",
            )
        # Manufacturing date = completion date; expiry = that date + the product's shelf life.
        execute(
            "UPDATE production_batches SET status = %s, actual_quantity = %s, completed_at = NOW(), "
            "expiry_date = DATE_ADD(CURDATE(), INTERVAL %s MONTH), "
            "completed_by = %s, progress_percent = 100 WHERE id = %s",
            (COMPLETED, produced, products.shelf_life(product), user_id, batch_id),
        )
        yield_note = (f"{fmt_quantity(produced)} {batch['unit']} produced "
                      f"({fmt_quantity(produced * 100 / Decimal(batch['planned_quantity']))}% of plan)")
        if not lots:
            yield_note += ", to be packed in buckets"
        _event(manufacturer_id, batch_id, user_id, "COMPLETED",
               yield_note + (f". {note}" if note else ""), 100)
        costs.save_cost_record(manufacturer_id, batch_id)
        if bucket_packaging.has_buckets(buckets):
            if dimension(batch["unit"]) != VOLUME:
                raise CatalogError(f"This batch is made in {batch['unit']}. Only paint measured "
                                   "in litres can be filled into buckets.", field="buckets",
                                   http_status=400)
            bucket_packaging.pack_batch(manufacturer_id, user_id, batch_id, buckets,
                                        f"Filled when batch {batch['batch_code']} was completed")
    return produced


def cancel_batch(manufacturer_id, user_id, batch_id, reason, write_off=False):
    """Cancel a batch. With ``write_off`` (batch in progress only) the recorded
    actual consumption is deducted as a loss and costed; otherwise no stock moves."""
    reason = (reason or "").strip()
    if not reason:
        raise CatalogError("Give a reason for cancelling the batch.", field="reason",
                           http_status=400)
    with transaction():
        batch = _lock_batch(manufacturer_id, batch_id)
        if batch["status"] == CANCELLED:
            raise CatalogError("This batch has already been cancelled.")
        if batch["status"] == COMPLETED:
            raise CatalogError("A completed batch cannot be cancelled.")
        if write_off:
            if batch["status"] != IN_PROGRESS:
                raise CatalogError("Materials can be written off only for a batch in progress.",
                                   field="write_off", http_status=400)
            lines = consumption_lines(batch_id)
            if all(l["actual_quantity"] is None for l in lines):
                raise CatalogError("Record the quantities actually used before writing them off.",
                                   field="consumption", http_status=400)
            _deduct(manufacturer_id, user_id, batch, lines)
        execute(
            "UPDATE production_batches SET status = %s, cancelled_at = NOW(), cancel_reason = %s "
            "WHERE id = %s", (CANCELLED, reason[:255], batch_id),
        )
        _event(manufacturer_id, batch_id, user_id, "CANCELLED",
               reason + (" (used materials written off)" if write_off else ""))
        if write_off:
            costs.save_cost_record(manufacturer_id, batch_id)


# --- Dashboard ----------------------------------------------------------------------
def stats(manufacturer_id):
    rows = query_all(
        "SELECT status, COUNT(*) AS n FROM production_batches WHERE manufacturer_id = %s "
        "GROUP BY status", (manufacturer_id,),
    )
    counts = {s: 0 for s in STATUSES}
    counts.update({r["status"]: int(r["n"]) for r in rows})
    return {"total": sum(counts.values()), "by_status": counts,
            "completed": counts[COMPLETED], "ongoing": counts[IN_PROGRESS],
            "planned": counts[DRAFT] + counts[PLANNED]}


def _month_keys(months):
    today = date.today()
    keys = []
    year, month = today.year, today.month
    for _ in range(months):
        keys.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return list(reversed(keys))


def charts(manufacturer_id):
    """Chart data for the manufacturer dashboard, all from MySQL."""
    keys = _month_keys(6)
    monthly = {r["month"]: int(r["n"]) for r in query_all(
        "SELECT DATE_FORMAT(completed_at, '%%Y-%%m') AS month, COUNT(*) AS n "
        "FROM production_batches WHERE manufacturer_id = %s AND status = 'COMPLETED' "
        "AND completed_at >= %s GROUP BY month",
        (manufacturer_id, f"{keys[0]}-01"),
    )}

    produced = {}
    for row in query_all(
        "SELECT p.product_name, p.unit AS product_unit, b.actual_quantity, b.unit "
        "FROM production_batches b JOIN products p ON p.id = b.product_id "
        "WHERE b.manufacturer_id = %s AND b.status = 'COMPLETED'", (manufacturer_id,),
    ):
        label = f"{row['product_name']} ({row['product_unit']})"
        produced[label] = produced.get(label, Decimal("0")) + convert(
            row["actual_quantity"], row["unit"], row["product_unit"])
    product_rows = sorted(produced.items(), key=lambda kv: kv[1], reverse=True)[:8]

    consumption = query_all(
        "SELECT m.material_name, m.unit, -SUM(t.quantity_change) AS used "
        "FROM inventory_transactions t JOIN raw_materials m ON m.id = t.raw_material_id "
        "WHERE t.manufacturer_id = %s AND t.movement_type = 'PRODUCTION_CONSUMPTION' "
        "GROUP BY m.id, m.material_name, m.unit ORDER BY used DESC LIMIT 8", (manufacturer_id,),
    )
    cost_report = costs.report(manufacturer_id)
    goods = query_all(
        "SELECT p.product_name, SUM(g.quantity_available) AS available, "
        "SUM(g.quantity_reserved) AS reserved FROM finished_goods_inventory g "
        "JOIN products p ON p.id = g.product_id WHERE g.manufacturer_id = %s "
        "GROUP BY p.id, p.product_name ORDER BY available DESC LIMIT 8", (manufacturer_id,),
    )
    month_labels = [datetime.strptime(k, "%Y-%m").strftime("%b %Y") for k in keys]
    return {
        "monthly": {"labels": month_labels, "values": [monthly.get(k, 0) for k in keys]},
        "products": {"labels": [k for k, _ in product_rows],
                     "values": [float(v) for _, v in product_rows]},
        "materials": {"labels": [f"{r['material_name']} ({r['unit']})" for r in consumption],
                      "values": [float(r["used"]) for r in consumption]},
        "costs": {"labels": [label for label, _ in cost_report["components"]],
                  "values": [float(v) for _, v in cost_report["components"]]},
        "inventory": {"labels": [r["product_name"] for r in goods],
                      "values": [int(r["available"]) for r in goods]},
        "has_data": bool(monthly or product_rows or consumption or goods),
    }


# --- Pages ---------------------------------------------------------------------------
def _get_or_404(batch_id):
    batch = get_batch(owner_id(), batch_id)
    if batch is None:
        abort(404)
    return batch


def _form_context(form, errors, preview=None, batch=None):
    mine = owner_id()
    return {
        "form": form, "errors": errors, "preview": preview, "batch": batch,
        "unit_choices": UNIT_CHOICES,
        "unit_kinds": {code: kind for code, (kind, _, _) in UNITS.items()},
        "products": query_all(
            "SELECT id, product_name, product_code, unit FROM products "
            "WHERE manufacturer_id = %s AND status = 'ACTIVE' ORDER BY product_name", (mine,),
        ),
        "formulations": query_all(
            "SELECT f.id, f.product_id, f.formulation_name, f.version_number, f.batch_quantity, "
            "f.batch_unit FROM formulations f WHERE f.manufacturer_id = %s AND f.status = 'ACTIVE' "
            "ORDER BY f.formulation_name", (mine,),
        ),
    }


def _batch_form(batch=None):
    """Create (batch None) or edit page. Buttons: check stock, create / save.

    New batches are created as Planned. The planned start date is no longer on
    the form; an existing date is kept when a batch is edited.
    """
    mine = owner_id()
    if batch is None:  # may be pre-filled from a formulation's material calculation
        form = {"product_id": request.args.get("product_id", ""),
                "formulation_id": request.args.get("formulation_id", ""),
                "planned_quantity": request.args.get("quantity", ""),
                "unit": request.args.get("unit", "")}
    else:
        form = {**batch, "planned_quantity": f"{batch['planned_quantity']:f}",
                "planned_start_date": batch["planned_start_date"].isoformat()
                if batch["planned_start_date"] else ""}
    errors, preview = {}, None
    if request.method == "POST":
        form = request.form.to_dict()
        action = request.form.get("action", "plan")
        source = dict(form)
        if batch is not None and "planned_start_date" not in source:
            source["planned_start_date"] = (batch["planned_start_date"].isoformat()
                                            if batch["planned_start_date"] else "")
        v = validate_batch(source, mine)
        errors = v.errors
        if not errors:
            if action == "preview":
                preview = requirements(mine, v.data["formulation"], v.data["planned_quantity"],
                                       v.data["unit"], batch["id"] if batch else None)
            elif batch is None:
                status = DRAFT if action == "draft" else PLANNED
                batch_id = create_batch(mine, mine, v.data, status)
                flash(f"Production batch {get_batch(mine, batch_id)['batch_code']} has been "
                      f"created as {STATUS_LABELS[status].lower()}.", "success")
                return redirect(url_for("production.detail", batch_id=batch_id))
            else:
                try:
                    update_batch(mine, mine, batch["id"], v.data)
                except CatalogError as exc:
                    flash(exc.message, "warning")
                    return redirect(url_for("production.detail", batch_id=batch["id"]))
                flash(f"Batch {batch['batch_code']} has been updated.", "success")
                return redirect(url_for("production.detail", batch_id=batch["id"]))
        else:
            flash("Please correct the highlighted fields and try again.", "danger")
    return render_template(
        "production/form.html", **_form_context(form, errors, preview, batch)
    ), (400 if errors else 200)


@production_bp.route("")
@role_required(ROLE_MANUFACTURER)
def index():
    mine = owner_id()
    q = search_text(request.args)
    status = request.args.get("status", "").upper()
    status = status if status in STATUSES and status != DRAFT else ""
    product_id = _as_int(request.args.get("product_id"))
    # On screen a draft is simply "Planned".
    statuses = EDITABLE if status == PLANNED else None
    return render_template(
        "production/list.html",
        batches=list_batches(mine, q, "" if statuses else status, product_id,
                             statuses=statuses),
        q=q, status=status, product_id=product_id,
        counts=stats(mine), status_labels=STATUS_LABELS,
        products=query_all("SELECT id, product_name FROM products WHERE manufacturer_id = %s "
                           "ORDER BY product_name", (mine,)),
    )


@production_bp.route("/new", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def create():
    return _batch_form()


@production_bp.route("/<int:batch_id>/expiry", methods=["POST"])
@role_required(ROLE_MANUFACTURER)
def set_expiry(batch_id):
    """Change the expiry date of a completed batch (it must be after manufacture)."""
    from datetime import date

    batch = _get_or_404(batch_id)
    try:
        expiry = date.fromisoformat((request.form.get("expiry_date") or "").strip())
    except ValueError:
        flash("Enter a valid expiry date.", "danger")
        return redirect(url_for("production.detail", batch_id=batch_id))
    if batch["status"] != COMPLETED or not batch["completed_at"]:
        flash("Only a completed batch has an expiry date.", "danger")
    elif expiry <= batch["completed_at"].date():
        flash("The expiry date must be after the manufacturing date.", "danger")
    else:
        execute("UPDATE production_batches SET expiry_date = %s WHERE id = %s "
                "AND manufacturer_id = %s", (expiry, batch_id, owner_id()))
        flash(f"Expiry date of batch {batch['batch_code']} set to {expiry:%d %b %Y}.", "success")
    return redirect(url_for("production.detail", batch_id=batch_id))


@production_bp.route("/<int:batch_id>")
@role_required(ROLE_MANUFACTURER)
def detail(batch_id):
    mine = owner_id()
    batch = _get_or_404(batch_id)
    lines = formulations.add_per_unit(
        consumption_lines(batch_id), batch["formulation_batch_quantity"],
        batch["formulation_batch_unit"], "formula_quantity", "formula_unit")
    committed = committed_by_material(mine, batch_id)
    for line in lines:
        line["committed"] = committed.get(line["raw_material_id"], Decimal("0"))
        line["free"] = max(Decimal(line["current_stock"]) - line["committed"], Decimal("0"))
        line["sufficient"] = Decimal(line["planned_quantity"]) <= line["free"]
        line["shortage"] = max(Decimal(line["planned_quantity"]) - line["free"], Decimal("0"))
    return render_template(
        "production/detail.html",
        batch=batch, lines=lines, history=events(batch_id),
        all_sufficient=all(l["sufficient"] for l in lines),
        lots=inventory.finished_goods_lots(mine, batch_id=batch_id),
        pack_sizes=[s for s in (batch["packaging_sizes"] or "").split(", ") if s],
        qr=passport_state(mine, batch) if batch["status"] == COMPLETED else None,
        bucket_stock=_bucket_stock(mine, batch) if batch["status"] == IN_PROGRESS else None,
        packing=_packing_state(mine, batch_id) if batch["status"] == COMPLETED else None,
        errors={},
    )


def _bucket_stock(manufacturer_id, batch):
    """Empty bucket stock for the completion form (only for batches made in litres)."""
    if dimension(batch["unit"]) != VOLUME:
        return None
    from modules import packaging

    return packaging.bucket_stock(manufacturer_id)


def _packing_state(manufacturer_id, batch_id):
    """Produced / packed / unpacked litres of a completed batch (Packaging module)."""
    from modules import packaging

    return packaging.batch_state(manufacturer_id, batch_id)


def passport_state(manufacturer_id, batch):
    """What the QR Paint Passport panel of a completed batch shows.

    step: "test" (quality approval not started), "testing" (in progress),
    "failed", "ready" (approved, no QR yet) or "issued".
    """
    test = quality.test_for_batch(manufacturer_id, batch["id"])
    passport = query_one(
        "SELECT passport_code, verify_token, status FROM digital_product_passports "
        "WHERE batch_id = %s", (batch["id"],))
    if passport:
        return {"step": "issued", "test": test, "passport": passport,
                "link": passports.verify_url(passport["verify_token"])}
    if test is None:
        step = "test"
    elif test["status"] == quality.PASSED:
        step = "ready"
    elif test["status"] == quality.FAILED:
        step = "failed"
    else:
        step = "testing"
    return {"step": step, "test": test, "passport": None, "link": None}


@production_bp.route("/<int:batch_id>/edit", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def edit(batch_id):
    batch = _get_or_404(batch_id)
    if batch["status"] not in EDITABLE:
        flash("Only draft or planned batches can be edited.", "warning")
        return redirect(url_for("production.detail", batch_id=batch_id))
    return _batch_form(batch)


def _run(batch_id, action, success):
    """Run a workflow step and flash its outcome."""
    try:
        action()
    except CatalogError as exc:
        if exc.http_status == 404:
            abort(404)
        flash(exc.message, "danger")
    else:
        flash(success, "success")
    return redirect(url_for("production.detail", batch_id=batch_id))


@production_bp.route("/<int:batch_id>/plan", methods=["POST"])
@role_required(ROLE_MANUFACTURER)
def plan(batch_id):
    batch = _get_or_404(batch_id)
    return _run(batch_id, lambda: plan_batch(owner_id(), owner_id(), batch_id),
                f"Batch {batch['batch_code']} is now planned.")


@production_bp.route("/<int:batch_id>/start", methods=["POST"])
@role_required(ROLE_MANUFACTURER)
def start(batch_id):
    batch = _get_or_404(batch_id)
    return _run(batch_id, lambda: start_batch(owner_id(), owner_id(), batch_id),
                f"Production of batch {batch['batch_code']} has started.")


@production_bp.route("/<int:batch_id>/progress", methods=["POST"])
@role_required(ROLE_MANUFACTURER)
def progress(batch_id):
    _get_or_404(batch_id)
    value = _as_int(request.form.get("progress"))
    note = (request.form.get("note") or "").strip()[:NOTE_MAX] or None
    return _run(batch_id, lambda: update_progress(
        owner_id(), owner_id(), batch_id, value if value is not None else -1, note),
        "Production progress has been updated.")


@production_bp.route("/<int:batch_id>/consumption", methods=["POST"])
@role_required(ROLE_MANUFACTURER)
def consumption(batch_id):
    """Save actual consumption, or save it and complete the batch."""
    batch = _get_or_404(batch_id)
    lines = consumption_lines(batch_id)
    entries = {line["raw_material_id"]: request.form.get(f"actual_{line['raw_material_id']}")
               for line in lines}
    values, errors = parse_consumption(entries, lines)
    if errors:
        flash("Please correct the consumption figures: " + " ".join(errors.values()), "danger")
        return redirect(url_for("production.detail", batch_id=batch_id))
    if request.form.get("action") == "complete":
        packaging = [{"pack_size": s, "packs": c} for s, c in zip(
            request.form.getlist("pack_size"), request.form.getlist("pack_count"))]
        note = (request.form.get("note") or "").strip()[:200] or None
        produced = (request.form.get("produced_quantity") or "").strip() or None
        from modules import packaging as bucket_packaging
        try:
            buckets = bucket_packaging.parse_counts(request.form)
        except CatalogError as exc:
            flash(exc.message, "danger")
            return redirect(url_for("production.detail", batch_id=batch_id) + "#complete")
        filled = bucket_packaging.has_buckets(buckets)
        return _run(
            batch_id,
            lambda: complete_batch(owner_id(), owner_id(), batch_id, packaging, note, values,
                                   produced, buckets),
            f"Batch {batch['batch_code']} has been completed. "
            + ("Raw material stock, empty bucket stock and finished paint stock are updated; any "
               "paint not filled stays unpacked in finished paint stock." if filled else
               "Raw material stock is updated; pack the paint in Packaging."
               if produced else "Raw material stock and finished goods are updated."),
        )
    return _run(batch_id, lambda: record_consumption(owner_id(), owner_id(), batch_id, values),
                "Actual consumption has been saved. Stock is deducted when the batch is completed.")


@production_bp.route("/<int:batch_id>/cancel", methods=["POST"])
@role_required(ROLE_MANUFACTURER)
def cancel(batch_id):
    batch = _get_or_404(batch_id)
    write_off = request.form.get("write_off") == "1"
    return _run(batch_id, lambda: cancel_batch(owner_id(), owner_id(), batch_id,
                                               request.form.get("reason"), write_off),
                f"Batch {batch['batch_code']} has been cancelled"
                + (" and the materials used were deducted from stock." if write_off else "."))

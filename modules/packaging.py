"""Paint Packaging & Bucket Requirement Management (manufacturer only).

Paint made by a completed production batch is packed into empty buckets of
five sizes: 1, 2, 4, 10 and 20 litres.

No second inventory system is created:
  * Empty buckets are raw materials (unit pcs, category "Packaging"), marked by
    ``raw_materials.bucket_litres``. They are created automatically the first
    time a manufacturer opens this module, bought and adjusted on the existing
    raw material Purchase / Adjust pages, and every movement is recorded in
    ``inventory_transactions`` like any other material.
  * Packed paint goes to ``finished_goods_inventory``: one lot per batch and
    pack size (an existing lot of the same size gets the new packs), with a
    PRODUCTION_OUTPUT movement.

Quality first: a completed batch is packed only after its quality test is
APPROVED (PASSED). A batch pending its test, or REJECTED, cannot be packed - on
the page, by a posted form or through the API.

Unpacked paint of a batch = its actual quantity produced - everything already
packed from it. A completed batch starts fully unpacked; what is not packed
stays as unpacked paint and can be packed later. Paint measured in litres is
packed in the buckets below; paint measured in kg (e.g. putty) is packed in its
product's own pack sizes (no container stock is tracked for those).

Confirming packaging is one transaction on locked rows (batch, then bucket
materials in id order): the buckets are checked and deducted, never below zero,
and at most the unpacked quantity can be packed. Nothing changes when any check
fails. Only batches made in litres or millilitres can be packed in buckets.
"""
from decimal import Decimal

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user

from database.db import execute, query_all, query_one, transaction
from modules import costs, inventory, report_export
from modules.catalog_common import (
    BASE_UNIT,
    VOLUME,
    CatalogError,
    convert,
    dimension,
    fmt_quantity,
    owner_id,
    round_quantity,
)
from modules.role_management import ROLE_MANUFACTURER, role_required

packaging_bp = Blueprint("packaging", __name__, url_prefix="/manufacturer/packaging")

BUCKET_SIZES = (1, 2, 4, 10, 20)  # litres
MAX_BUCKETS = 1_000_000            # per size in one packaging
BUCKET_CATEGORY = "Packaging"
LOW_BUCKETS = 10                   # warn below this many empty buckets of a size
NOTE_MAX = 200
RECENT = 8
ZERO = Decimal("0")


def bucket_code(size):
    return f"BKT-{size:02d}L"


def pack_size_text(size):
    """The finished goods pack size of a bucket, e.g. '10 L' (as on product pages)."""
    return f"{size} L"


def packaging_code(manufacturer_id, number):
    """Unique packaging ID, e.g. PKG-007-00003 (manufacturer 7, its 3rd packaging)."""
    return f"PKG-{manufacturer_id:03d}-{number:05d}"


def litres(quantity, unit):
    """A volume in litres (Decimal)."""
    return round_quantity(convert(quantity, unit, "L"))


def is_volume(unit):
    return bool(unit) and dimension(unit) == VOLUME


# =========================================================================================
# Empty bucket stock (raw materials)
# =========================================================================================
def ensure_buckets(manufacturer_id):
    """Create the five empty-bucket materials the manufacturer does not have yet
    (stock 0; stock is added with the raw material Purchase page)."""
    have = {r["bucket_litres"] for r in query_all(
        "SELECT bucket_litres FROM raw_materials WHERE manufacturer_id = %s "
        "AND bucket_litres IS NOT NULL", (manufacturer_id,))}
    missing = [s for s in BUCKET_SIZES if s not in have]
    if not missing:
        return
    with transaction():
        for size in missing:
            code = bucket_code(size)
            taken = query_one("SELECT 1 FROM raw_materials WHERE manufacturer_id = %s AND "
                              "material_code = %s", (manufacturer_id, code))
            if taken:  # the manufacturer already uses this code for something else
                code = f"{code}-PKG"
            execute(
                "INSERT IGNORE INTO raw_materials (manufacturer_id, material_code, material_name, "
                "category, description, unit, opening_stock, current_stock, minimum_stock, "
                "unit_price, supplier_name, bucket_litres) "
                "VALUES (%s, %s, %s, %s, %s, 'pcs', 0, 0, %s, 0, %s, %s)",
                (manufacturer_id, code, f"Empty paint bucket {size} L", BUCKET_CATEGORY,
                 f"Empty {size} litre bucket used by Paint Packaging.", LOW_BUCKETS,
                 "Not set", size),
            )


def bucket_stock(manufacturer_id):
    """{size: material row} for the five bucket sizes (created when missing)."""
    ensure_buckets(manufacturer_id)
    rows = query_all(
        "SELECT id, material_code, material_name, current_stock, minimum_stock, status, "
        "bucket_litres FROM raw_materials WHERE manufacturer_id = %s AND bucket_litres IS NOT NULL",
        (manufacturer_id,))
    stock = {r["bucket_litres"]: r for r in rows}
    for row in stock.values():
        row["available"] = int(row["current_stock"])
        row["state"] = ("out" if row["available"] <= 0 else
                        "low" if row["available"] <= max(int(row["minimum_stock"]), 0) else "in")
    return {s: stock[s] for s in BUCKET_SIZES if s in stock}


# =========================================================================================
# Batches and what is left to pack
# =========================================================================================
BATCH_SELECT = (
    "SELECT b.id, b.batch_code, b.product_id, b.actual_quantity, b.unit, b.completed_at, "
    "b.expiry_date, p.product_name, p.product_code, p.packaging_sizes, "
    "qt.status AS quality_status, qt.remarks AS quality_remarks "
    "FROM production_batches b JOIN products p ON p.id = b.product_id "
    "LEFT JOIN quality_tests qt ON qt.batch_id = b.id "
    "WHERE b.manufacturer_id = %s AND b.status = 'COMPLETED'"
)


def _packed(units):
    """{batch_id: quantity already packed, in the batch's base unit (L or kg)}.

    ``units`` maps batch id -> batch unit."""
    if not units:
        return {}
    marks = ", ".join(["%s"] * len(units))
    packed = {}
    for lot in query_all(
            "SELECT batch_id, pack_quantity, pack_unit, quantity_produced "
            f"FROM finished_goods_inventory WHERE batch_id IN ({marks})", tuple(units)):
        unit = units[lot["batch_id"]]
        if dimension(lot["pack_unit"]) == dimension(unit):
            packed[lot["batch_id"]] = packed.get(lot["batch_id"], ZERO) + convert(
                lot["pack_quantity"] * lot["quantity_produced"], lot["pack_unit"],
                BASE_UNIT[dimension(unit)])
    return packed


def _decorate(batches):
    from modules.quality import PASSED, PENDING, QC_LABELS

    packed = _packed({b["id"]: b["unit"] for b in batches})
    for b in batches:
        b["volume"] = is_volume(b["unit"])
        b["base_unit"] = BASE_UNIT[dimension(b["unit"])]
        # Field names say "_l" (litres); for paint made in kg they are in kg.
        b["produced_l"] = round_quantity(convert(b["actual_quantity"] or 0, b["unit"],
                                                 b["base_unit"]))
        b["packed_l"] = round_quantity(packed.get(b["id"], ZERO))
        b["unpacked_l"] = max(b["produced_l"] - b["packed_l"], ZERO)
        b["packing_state"] = ("done" if b["unpacked_l"] == 0 else
                              "partial" if b["packed_l"] > 0 else "waiting")
        b["quality_status"] = b["quality_status"] or PENDING
        b["quality_ok"] = b["quality_status"] == PASSED
        b["quality_label"] = QC_LABELS[b["quality_status"]]
        b["sizes"] = [s for s in (b["packaging_sizes"] or "").split(", ") if s]
    return batches


def quality_block(batch):
    """Why ``batch`` may not be packed (None when its quality test is approved)."""
    from modules.quality import FAILED

    if batch["quality_ok"]:
        return None
    if batch["quality_status"] == FAILED:
        reason = f" Reason: {batch['quality_remarks']}." if batch["quality_remarks"] else ""
        return (f"Batch {batch['batch_code']} is Quality Rejected, so it cannot be packed, sold, "
                f"delivered or given a QR Paint Passport.{reason}")
    return (f"Batch {batch['batch_code']} is {batch['quality_label']}. Paint can be packed only "
            "after its quality test is approved (Quality Control).")


PACKING_LABELS = {"waiting": "Not packed", "partial": "Partly packed", "done": "Fully packed",
                  "na": "Not packable"}


def completed_batches(manufacturer_id, product_id=None):
    sql = BATCH_SELECT
    params = [manufacturer_id]
    if product_id:
        sql += " AND b.product_id = %s"
        params.append(product_id)
    return _decorate(query_all(sql + " ORDER BY b.completed_at DESC, b.id DESC", params))


def get_batch(manufacturer_id, batch_id):
    rows = query_all(BATCH_SELECT + " AND b.id = %s", (manufacturer_id, batch_id))
    return _decorate(rows)[0] if rows else None


def batch_state(manufacturer_id, batch_id):
    """Packing figures of one batch for other pages (None if not a completed batch)."""
    return get_batch(manufacturer_id, batch_id)


# =========================================================================================
# The bucket requirement calculator
# =========================================================================================
def parse_counts(source):
    """{size: buckets} from form fields buckets_1 ... buckets_20 (or a JSON dict).
    Raises CatalogError for anything that is not a whole number of 0 or more."""
    counts, errors = {}, {}
    for size in BUCKET_SIZES:
        raw = source.get(f"buckets_{size}")
        if raw is None or (isinstance(raw, str) and raw.strip() == ""):
            counts[size] = 0
            continue
        if isinstance(raw, bool):
            errors[size] = raw
            continue
        text = str(raw).strip()
        if isinstance(raw, int) or text.isdigit():
            value = int(text)
            if value <= MAX_BUCKETS:
                counts[size] = value
                continue
        errors[size] = raw
    if errors:
        sizes = ", ".join(f"{s} L" for s in errors)
        raise CatalogError(f"Enter a whole number of buckets (0 to {MAX_BUCKETS:,}) for: {sizes}.",
                           field="buckets", http_status=400)
    return counts


def capacity_error(capacity, available_l):
    return (f"Total bucket capacity ({fmt_quantity(capacity)} L) exceeds available production "
            f"quantity ({fmt_quantity(available_l)} L). Please reduce the bucket quantities.")


def calculate(counts, unpacked_l, stock=None):
    """The bucket requirement figures for an allocation.

    counts: {size: buckets}; unpacked_l: litres available to pack;
    stock: {size: material row} to check availability (optional).
    Returns a dict with one line per size, totals and the problems found.
    """
    lines, problems = [], []
    for size in BUCKET_SIZES:
        buckets = int(counts.get(size) or 0)
        line = {"size": size, "buckets": buckets, "capacity": Decimal(size * buckets),
                "available": None, "short": 0}
        if stock is not None:
            row = stock.get(size)
            line["available"] = row["available"] if row else 0
            line["short"] = max(buckets - line["available"], 0)
            if buckets and row and row["status"] != "ACTIVE":
                problems.append(f"The {size} L bucket material is inactive. Activate it under "
                                "Raw Materials before packing.")
            elif line["short"]:
                problems.append(f"Not enough empty {size} L buckets: {line['available']:,} in "
                                f"stock, {buckets:,} needed ({line['short']:,} short).")
        lines.append(line)
    total_buckets = sum(l["buckets"] for l in lines)
    capacity = sum((l["capacity"] for l in lines), ZERO)
    unpacked_l = round_quantity(unpacked_l)
    if total_buckets == 0:
        problems.insert(0, "Enter the number of buckets for at least one size.")
    elif capacity > unpacked_l:
        problems.insert(0, capacity_error(capacity, unpacked_l))
    packed = capacity if capacity <= unpacked_l else ZERO
    return {
        "lines": lines,
        "total_buckets": total_buckets,
        "capacity": round_quantity(capacity),
        "packed": round_quantity(packed),
        "unpacked_before": unpacked_l,
        "remaining": round_quantity(unpacked_l - packed),
        "over": capacity > unpacked_l,
        "problems": problems,
        "ok": not problems,
    }


# =========================================================================================
# Confirming packaging
# =========================================================================================
def _add_lot(manufacturer_id, user_id, batch, pack_size, pack_quantity, pack_unit, packs,
             reason):
    """Add ``packs`` to the batch's finished goods lot of ``pack_size`` (one lot per size)."""
    lot = query_one("SELECT * FROM finished_goods_inventory WHERE batch_id = %s AND pack_size = %s "
                    "FOR UPDATE", (batch["id"], pack_size))
    if lot:
        execute("UPDATE finished_goods_inventory SET quantity_produced = quantity_produced + %s, "
                "quantity_available = quantity_available + %s WHERE id = %s",
                (packs, packs, lot["id"]))
        lot_id, available = lot["id"], lot["quantity_available"] + packs
    else:
        _, lot_id = execute(
            "INSERT INTO finished_goods_inventory (manufacturer_id, product_id, batch_id, "
            "pack_size, pack_quantity, pack_unit, quantity_produced, quantity_available, "
            "manufactured_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (manufacturer_id, batch["product_id"], batch["id"], pack_size, pack_quantity,
             pack_unit, packs, packs, batch["completed_at"]))
        available = packs
    inventory.record_movement(
        manufacturer_id, user_id, inventory.FINISHED_GOOD, "PRODUCTION_OUTPUT", packs,
        available, inventory.PACK_UNIT, finished_good_id=lot_id, batch_id=batch["id"],
        reason=reason)
    return lot_id


def _add_packs(manufacturer_id, user_id, batch, size, buckets, code):
    """Add buckets of one size to the batch's finished goods lot."""
    return _add_lot(manufacturer_id, user_id, batch, pack_size_text(size), size, "L", buckets,
                    f"Packaging {code} of batch {batch['batch_code']}")


def _locked_batch(manufacturer_id, batch_id):
    """Lock the batch row and return its packing figures; refuse unless quality approved."""
    locked = query_one("SELECT id FROM production_batches WHERE id = %s AND manufacturer_id = %s "
                       "FOR UPDATE", (batch_id, manufacturer_id))
    if locked is None:
        raise CatalogError("Production batch not found.", http_status=404)
    batch = get_batch(manufacturer_id, batch_id)
    if batch is None:
        raise CatalogError("Only a completed production batch can be packed.")
    blocked = quality_block(batch)
    if blocked:
        raise CatalogError(blocked)
    return batch


def pack_sizes_batch(manufacturer_id, user_id, batch_id, entries, note=None):
    """Pack paint that is not measured in litres (e.g. putty in kg) in its product's
    own pack sizes: [{"pack_size": "20 kg", "packs": 3}, ...]. The total may not
    exceed the unpacked quantity. Returns the quantity packed (base unit)."""
    from modules.production import parse_packaging

    with transaction():
        batch = _locked_batch(manufacturer_id, batch_id)
        if batch["volume"]:
            raise CatalogError("Paint measured in litres is packed in buckets.", field="packaging",
                               http_status=400)
        product = {"product_name": batch["product_name"],
                   "packaging_sizes": batch["packaging_sizes"]}
        lots, total = parse_packaging(entries, product, batch["unit"])
        total = round_quantity(convert(total, batch["unit"], batch["base_unit"]))
        if total > batch["unpacked_l"]:
            raise CatalogError(
                f"Total packed quantity ({fmt_quantity(total)} {batch['base_unit']}) exceeds the "
                f"available production quantity ({fmt_quantity(batch['unpacked_l'])} "
                f"{batch['base_unit']}). Please reduce the pack quantities.", field="packaging")
        reason = f"Packed after quality approval: batch {batch['batch_code']}"
        if note:
            reason = f"{reason} ({str(note).strip()[:NOTE_MAX]})"
        for lot in lots:
            _add_lot(manufacturer_id, user_id, batch, lot["pack_size"], lot["pack_quantity"],
                     lot["pack_unit"], lot["packs"], reason[:255])
    return total


def pack_batch(manufacturer_id, user_id, batch_id, counts, note=None):
    """Confirm packaging of a quality-approved batch: check buckets and quantity,
    deduct the empty buckets, add the packs to finished goods and record the
    packaging. Returns its code. All or nothing."""
    note = (note or "").strip()[:NOTE_MAX] or None
    ensure_buckets(manufacturer_id)
    with transaction():
        batch = _locked_batch(manufacturer_id, batch_id)
        if not batch["volume"]:
            raise CatalogError(f"Batch {batch['batch_code']} was made in {batch['unit']}. Only "
                               "paint measured in litres can be packed in buckets.")
        rows = query_all("SELECT id, bucket_litres FROM raw_materials WHERE manufacturer_id = %s "
                         "AND bucket_litres IS NOT NULL", (manufacturer_id,))
        ids = {r["bucket_litres"]: r["id"] for r in rows}
        locked_materials = inventory.lock_materials(manufacturer_id, list(ids.values()))
        stock = {}
        for size, material_id in ids.items():
            row = dict(locked_materials[material_id])
            row["available"] = int(row["current_stock"])
            stock[size] = row
        result = calculate(counts, batch["unpacked_l"], stock)
        if not result["ok"]:
            raise CatalogError(" ".join(result["problems"]), field="buckets")

        number = query_one("SELECT COALESCE(MAX(run_number), 0) + 1 AS n FROM packaging_runs "
                           "WHERE manufacturer_id = %s", (manufacturer_id,))["n"]
        code = packaging_code(manufacturer_id, number)
        _, run_id = execute(
            "INSERT INTO packaging_runs (manufacturer_id, run_number, packaging_code, batch_id, "
            "product_id, total_buckets, total_litres, unpacked_before, unpacked_after, note, "
            "packed_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (manufacturer_id, number, code, batch_id, batch["product_id"],
             result["total_buckets"], result["packed"], result["unpacked_before"],
             result["remaining"], note, user_id))
        for line in result["lines"]:
            if not line["buckets"]:
                continue
            material = locked_materials[ids[line["size"]]]
            inventory.change_material_stock(
                manufacturer_id, user_id, material, -line["buckets"], "PRODUCTION_CONSUMPTION",
                reason=f"Packaging {code}: batch {batch['batch_code']}")
            lot_id = _add_packs(manufacturer_id, user_id, batch, line["size"], line["buckets"], code)
            # The bucket's purchase price now (the costing method used for every
            # material: the price at the moment its stock is deducted), kept for
            # profit reports whatever the price later becomes.
            execute("INSERT INTO packaging_run_items (run_id, bucket_litres, buckets, litres, "
                    "raw_material_id, finished_good_id, bucket_unit_cost, bucket_cost_source) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, 'PACKING')",
                    (run_id, line["size"], line["buckets"], line["capacity"], material["id"],
                     lot_id, material["unit_price"]))
        # The batch's cost record now includes these buckets.
        costs.save_cost_record(manufacturer_id, batch_id)
    return code


# =========================================================================================
# Reading: history, dashboard figures
# =========================================================================================
RUN_SELECT = (
    "SELECT r.*, b.batch_code, b.unit AS batch_unit, p.product_name, p.product_code, "
    "u.full_name AS packed_by_name "
    "FROM packaging_runs r JOIN production_batches b ON b.id = r.batch_id "
    "JOIN products p ON p.id = r.product_id LEFT JOIN users u ON u.id = r.packed_by "
    "WHERE r.manufacturer_id = %s"
)


def _with_items(runs):
    if not runs:
        return runs
    marks = ", ".join(["%s"] * len(runs))
    items = {}
    for row in query_all(f"SELECT run_id, bucket_litres, buckets FROM packaging_run_items "
                         f"WHERE run_id IN ({marks})", tuple(r["id"] for r in runs)):
        items.setdefault(row["run_id"], {})[row["bucket_litres"]] = row["buckets"]
    for run in runs:
        run["buckets"] = {s: items.get(run["id"], {}).get(s, 0) for s in BUCKET_SIZES}
    return runs


def history(manufacturer_id, product_id=None, batch_id=None, limit=None):
    sql, params = RUN_SELECT, [manufacturer_id]
    if product_id:
        sql += " AND r.product_id = %s"
        params.append(product_id)
    if batch_id:
        sql += " AND r.batch_id = %s"
        params.append(batch_id)
    sql += " ORDER BY r.packed_at DESC, r.id DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return _with_items(query_all(sql, params))


def get_run(manufacturer_id, code):
    rows = _with_items(query_all(RUN_SELECT + " AND r.packaging_code = %s",
                                 (manufacturer_id, code)))
    return rows[0] if rows else None


def usage_by_size(runs):
    """Buckets used and litres packed per size over the given runs."""
    rows = []
    for size in BUCKET_SIZES:
        n = sum(r["buckets"][size] for r in runs)
        rows.append({"size": size, "buckets": n, "litres": Decimal(n * size)})
    return rows


def dashboard(manufacturer_id):
    batches = completed_batches(manufacturer_id)
    volume = [b for b in batches if b["volume"]]
    used = query_one(
        "SELECT COALESCE(SUM(i.buckets), 0) AS n FROM packaging_run_items i "
        "JOIN packaging_runs r ON r.id = i.run_id WHERE r.manufacturer_id = %s",
        (manufacturer_id,))["n"]
    return {
        "produced": round_quantity(sum((b["produced_l"] for b in volume), ZERO)),
        "packed": round_quantity(sum((b["packed_l"] for b in volume), ZERO)),
        "unpacked": round_quantity(sum((b["unpacked_l"] for b in volume), ZERO)),
        "buckets_used": int(used),
        # Ready to pack: quality approved with paint left (litres in buckets, kg in packs).
        "waiting": [b for b in batches if b["unpacked_l"] > 0 and b["quality_ok"]],
        # Not packable yet (Pending Quality Test) or never (Quality Rejected).
        "not_approved": [b for b in batches if b["unpacked_l"] > 0 and not b["quality_ok"]],
    }


def products_with_batches(manufacturer_id):
    return query_all("SELECT DISTINCT p.id, p.product_name FROM production_batches b "
                     "JOIN products p ON p.id = b.product_id WHERE b.manufacturer_id = %s "
                     "AND b.status = 'COMPLETED' ORDER BY p.product_name", (manufacturer_id,))


# =========================================================================================
# PDF report
# =========================================================================================
def report_pdf(runs, usage, filters_text, company):
    pdf = report_export._Pdf("CoatWise - Packaging report")
    pdf.write("Paint Packaging Report", 16, True, 24)
    for line in (f"Manufacturer: {company}", f"Filters: {filters_text}",
                 f"Packaging records: {len(runs)}",
                 f"Total buckets used: {sum(r['total_buckets'] for r in runs):,}",
                 f"Total paint packed: {fmt_quantity(sum((r['total_litres'] for r in runs), ZERO))} L"):
        pdf.write(line, 9.5, False, 14)
    pdf.y -= 6
    report_export._table(pdf, {
        "title": "Bucket usage by size", "empty": "No buckets used.", "truncated": False,
        "note": None,
        "columns": [{"key": "label", "label": "Bucket size", "kind": "text"},
                    {"key": "buckets", "label": "Buckets used", "kind": "int"},
                    {"key": "litres", "label": "Paint packed (L)", "kind": "qty"}],
        "rows": [{"label": f"{u['size']} L", "buckets": u["buckets"], "litres": u["litres"]}
                 for u in usage],
        "totals": {"label": "Total", "buckets": sum(u["buckets"] for u in usage),
                   "litres": sum((u["litres"] for u in usage), ZERO)},
    })
    columns = [{"key": "packaging_code", "label": "Packaging ID", "kind": "text"},
               {"key": "date", "label": "Date", "kind": "text"},
               {"key": "batch_code", "label": "Batch", "kind": "text"},
               {"key": "product_name", "label": "Product", "kind": "text"}]
    columns += [{"key": f"b{s}", "label": f"{s} L", "kind": "int"} for s in BUCKET_SIZES]
    columns += [{"key": "total_buckets", "label": "Buckets", "kind": "int"},
                {"key": "total_litres", "label": "Packed (L)", "kind": "qty"},
                {"key": "unpacked_after", "label": "Unpacked after (L)", "kind": "qty"}]
    rows = []
    for r in runs:
        row = {k: r[k] for k in ("packaging_code", "batch_code", "product_name", "total_buckets",
                                 "total_litres", "unpacked_after")}
        row["date"] = r["packed_at"].strftime("%d %b %Y %H:%M")
        row.update({f"b{s}": r["buckets"][s] for s in BUCKET_SIZES})
        rows.append(row)
    totals = {"packaging_code": "Total", "total_buckets": sum(r["total_buckets"] for r in runs),
              "total_litres": sum((r["total_litres"] for r in runs), ZERO)}
    totals.update({f"b{s}": sum(r["buckets"][s] for r in runs) for s in BUCKET_SIZES})
    report_export._table(pdf, {"title": "Packaging history", "empty": "No packaging recorded.",
                               "truncated": False, "note": None, "columns": columns,
                               "rows": rows, "totals": totals})
    return pdf.build()


# =========================================================================================
# Pages
# =========================================================================================
def _as_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def has_buckets(counts):
    return any(int(n or 0) > 0 for n in (counts or {}).values())


@packaging_bp.route("")
@role_required(ROLE_MANUFACTURER)
def index():
    mine = owner_id()
    stock = bucket_stock(mine)
    return render_template(
        "packaging/index.html", figures=dashboard(mine), stock=stock,
        low=[s for s, r in stock.items() if r["state"] != "in"],
        recent=history(mine, limit=RECENT), labels=PACKING_LABELS)


@packaging_bp.route("/batch/<int:batch_id>", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def pack(batch_id):
    mine = owner_id()
    batch = get_batch(mine, batch_id)
    if batch is None:
        abort(404)
    page = {"batch": batch, "sizes": BUCKET_SIZES, "labels": PACKING_LABELS, "note": "",
            "runs": history(mine, batch_id=batch_id), "blocked": quality_block(batch),
            "stock": {}, "counts": {}, "result": None, "checked": False}
    if page["blocked"]:
        # Pending Quality Test or Quality Rejected: nothing can be packed, however it is posted.
        if request.method == "POST":
            flash(page["blocked"], "danger")
        return render_template("packaging/pack.html", **page), (409 if request.method == "POST"
                                                                else 200)
    if not batch["volume"]:
        return _pack_in_sizes(mine, batch, page)
    stock = bucket_stock(mine)
    counts = {s: 0 for s in BUCKET_SIZES}
    form_error, note, checked, parsed = None, "", False, True
    if request.method == "POST":
        checked = True
        note = (request.form.get("note") or "").strip()[:NOTE_MAX]
        try:
            counts = parse_counts(request.form)
        except CatalogError as exc:
            form_error, parsed = exc.message, False
            counts = {s: request.form.get(f"buckets_{s}", "") for s in BUCKET_SIZES}
        if parsed and request.form.get("action") == "confirm":
            try:
                code = pack_batch(mine, current_user.id, batch_id, counts, note)
            except CatalogError as exc:
                if exc.http_status == 404:
                    abort(404)
                form_error = exc.message
            else:
                flash(f"Packaging {code} completed: the packs were added to finished paint "
                      "stock and the empty buckets were deducted.", "success")
                return redirect(url_for("packaging.run", code=code))
            batch = get_batch(mine, batch_id)
            stock = bucket_stock(mine)
    # "Calculate" (and a refused confirmation) shows the figures and every problem found.
    result = calculate(counts, batch["unpacked_l"], stock) if parsed else None
    if form_error:
        flash(form_error, "danger")
    return render_template("packaging/pack.html", batch=batch, stock=stock, counts=counts,
                           result=result, checked=checked, note=note, sizes=BUCKET_SIZES,
                           labels=PACKING_LABELS,
                           runs=history(mine, batch_id=batch_id)), (400 if form_error else 200)


def _pack_in_sizes(manufacturer_id, batch, page):
    """The pack page of a quality-approved batch made in kg (product pack sizes)."""
    if request.method == "POST":
        entries = [{"pack_size": s, "packs": c} for s, c in zip(
            request.form.getlist("pack_size"), request.form.getlist("pack_count"))]
        note = (request.form.get("note") or "").strip()[:NOTE_MAX]
        try:
            total = pack_sizes_batch(manufacturer_id, current_user.id, batch["id"], entries, note)
        except CatalogError as exc:
            if exc.http_status == 404:
                abort(404)
            flash(exc.message, "danger")
            page["note"] = note
            return render_template("packaging/pack.html", **page), 400
        flash(f"{fmt_quantity(total)} {batch['base_unit']} of batch {batch['batch_code']} packed "
              "and added to finished paint stock.", "success")
        return redirect(url_for("packaging.pack", batch_id=batch["id"]))
    return render_template("packaging/pack.html", **page)


@packaging_bp.route("/runs/<code>")
@role_required(ROLE_MANUFACTURER)
def run(code):
    record = get_run(owner_id(), code)
    if record is None:
        abort(404)
    batch = get_batch(owner_id(), record["batch_id"])
    return render_template("packaging/run.html", run=record, batch=batch, sizes=BUCKET_SIZES,
                           labels=PACKING_LABELS)


def _history_filters():
    mine = owner_id()
    products = products_with_batches(mine)
    product_id = _as_int(request.args.get("product_id"))
    if product_id not in {p["id"] for p in products}:
        product_id = None
    batches = [b for b in completed_batches(mine, product_id) if b["volume"]]
    batch_id = _as_int(request.args.get("batch_id"))
    if batch_id not in {b["id"] for b in batches}:
        batch_id = None
    return products, batches, product_id, batch_id


@packaging_bp.route("/history")
@role_required(ROLE_MANUFACTURER)
def history_page():
    products, batches, product_id, batch_id = _history_filters()
    runs = history(owner_id(), product_id, batch_id)
    return render_template("packaging/history.html", runs=runs, usage=usage_by_size(runs),
                           products=products, batches=batches, product_id=product_id,
                           batch_id=batch_id, sizes=BUCKET_SIZES)


@packaging_bp.route("/history.pdf")
@role_required(ROLE_MANUFACTURER)
def history_pdf():
    products, batches, product_id, batch_id = _history_filters()
    runs = history(owner_id(), product_id, batch_id)
    parts = []
    if product_id:
        parts.append("Product " + next(p["product_name"] for p in products if p["id"] == product_id))
    if batch_id:
        parts.append("Batch " + next(b["batch_code"] for b in batches if b["id"] == batch_id))
    pdf = report_pdf(runs, usage_by_size(runs), ", ".join(parts) or "All products and batches",
                     current_user.company_name or current_user.full_name)
    return Response(pdf, mimetype="application/pdf", headers={
        "Content-Disposition": 'attachment; filename="packaging-report.pdf"'})

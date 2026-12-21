"""Phase 4 - Cost Management.

Cost of a production batch:

  raw material cost  = sum over ingredients of
                       actual quantity consumed x purchase price per unit
                       (the price of the material when its stock was deducted)
  bucket cost        = sum over packing lines of
                       empty buckets used x the bucket's price saved at packing
  total cost         = raw material cost + bucket cost + labour + electricity
                       + water (+ machinery, packaging and other on older batches)
  paint cost         = total cost - bucket cost
  cost per unit      = total cost / actual quantity produced (average)
  cost per pack      = paint cost per unit x pack size + that pack's bucket

The raw material and bucket costs are calculated. No expense is entered per
batch any more: labour, electricity and water charges are managed in
Manufacturer -> Operating Expenses (modules/operating_expenses) and charged in
the Profit & Loss. Batches that already have expenses (labour, electricity,
water, machinery, packaging, other) keep them, shown read-only. A batch with a
packaging expense already paid for its buckets, so its buckets are not counted
a second time. Before a batch
is completed its raw material cost is an *estimate* (planned quantity x current
price). Completed and cancelled batches keep their figures in
``production_costs`` as history; adding or removing an expense afterwards
recalculates that record.
"""
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from database.db import execute, query_all, query_one, transaction
from modules.catalog_common import (
    CatalogError,
    Validator,
    convert,
    like_pattern,
    owner_id,
    search_text,
)
from modules.role_management import ROLE_MANUFACTURER, role_required

costs_bp = Blueprint("costs", __name__, url_prefix="/manufacturer/costs")

# Expense types batches may already have: shown (and counted) where a batch
# has them. None can be entered per batch any more.
EXPENSE_CATEGORIES = (
    ("LABOUR", "Labour charges"),
    ("ELECTRICITY", "Electricity charges"),
    ("WATER", "Water charges"),
    ("MACHINERY", "Machinery / operational"),
    ("PACKAGING", "Packaging"),
    ("OTHER", "Other production expenses"),
)
ENTRY_CATEGORIES = ()
EXPENSE_LABELS = dict(EXPENSE_CATEGORIES)
# expense category -> production_costs column
COST_COLUMNS = {
    "LABOUR": "labour_cost",
    "ELECTRICITY": "electricity_cost",
    "WATER": "water_cost",
    "MACHINERY": "machinery_cost",
    "PACKAGING": "packaging_cost",
    "OTHER": "other_cost",
}
FINAL_STATUSES = ("COMPLETED", "CANCELLED")
MONEY = Decimal("0.01")
UNIT_COST = Decimal("0.0001")
ZERO = Decimal("0")


def money(value):
    return Decimal(value).quantize(MONEY, rounding=ROUND_HALF_UP)


def material_cost(quantity, unit_price):
    """Actual quantity consumed x purchase price per unit, in rupees."""
    return money(Decimal(quantity) * Decimal(unit_price))


# --- Expenses -----------------------------------------------------------------------
def parse_date(value):
    text = str(value or "").strip()
    if not text:
        return None, None
    try:
        return date.fromisoformat(text), None
    except ValueError:
        return None, "Enter the date as YYYY-MM-DD."


def validate_expense(source):
    v = Validator(source)
    category = v.raw("category").upper()
    if category not in dict(ENTRY_CATEGORIES):
        v.error("category", "Expenses are no longer entered per batch: labour, electricity "
                            "and water charges are managed in Operating Expenses. Raw "
                            "material and bucket costs are calculated automatically.")
    v.data["category"] = category
    v.text("description", "Description", 255, required=False)
    v.price("amount", "Amount", positive=True)
    expense_date, problem = parse_date(source.get("expense_date"))
    if problem:
        v.error("expense_date", problem)
    v.data["expense_date"] = expense_date
    return v


def _lock_batch(manufacturer_id, batch_id):
    batch = query_one(
        "SELECT id, status, batch_code FROM production_batches "
        "WHERE id = %s AND manufacturer_id = %s FOR UPDATE",
        (batch_id, manufacturer_id),
    )
    if batch is None:
        raise CatalogError("Production batch not found.", http_status=404)
    return batch


def _event(manufacturer_id, batch_id, user_id, event_type, note):
    execute(
        "INSERT INTO production_events (batch_id, manufacturer_id, event_type, note, performed_by) "
        "VALUES (%s, %s, %s, %s, %s)",
        (batch_id, manufacturer_id, event_type, note[:500], user_id),
    )


def add_expense(manufacturer_id, user_id, batch_id, data):
    with transaction():
        batch = _lock_batch(manufacturer_id, batch_id)
        _, expense_id = execute(
            "INSERT INTO production_expenses (batch_id, manufacturer_id, category, description, "
            "amount, expense_date, recorded_by) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (batch_id, manufacturer_id, data["category"], data["description"], data["amount"],
             data["expense_date"], user_id),
        )
        _event(manufacturer_id, batch_id, user_id, "EXPENSE_ADDED",
               f"{EXPENSE_LABELS[data['category']]}: ₹{data['amount']:,.2f}"
               + (f" ({data['description']})" if data["description"] else ""))
        if batch["status"] in FINAL_STATUSES:
            save_cost_record(manufacturer_id, batch_id)
    return expense_id


def delete_expense(manufacturer_id, user_id, expense_id):
    with transaction():
        expense = query_one(
            "SELECT id, batch_id, category, amount FROM production_expenses "
            "WHERE id = %s AND manufacturer_id = %s",
            (expense_id, manufacturer_id),
        )
        if expense is None:
            raise CatalogError("Expense not found.", http_status=404)
        batch = _lock_batch(manufacturer_id, expense["batch_id"])
        execute("DELETE FROM production_expenses WHERE id = %s", (expense_id,))
        _event(manufacturer_id, batch["id"], user_id, "EXPENSE_REMOVED",
               f"{EXPENSE_LABELS[expense['category']]}: ₹{expense['amount']:,.2f}")
        if batch["status"] in FINAL_STATUSES:
            save_cost_record(manufacturer_id, batch["id"])
    return expense["batch_id"]


def expenses(batch_id):
    rows = query_all(
        "SELECT e.id, e.category, e.description, e.amount, e.expense_date, e.created_at, "
        "u.full_name AS recorded_by_name FROM production_expenses e "
        "LEFT JOIN users u ON u.id = e.recorded_by WHERE e.batch_id = %s ORDER BY e.id",
        (batch_id,),
    )
    for row in rows:
        row["category_label"] = EXPENSE_LABELS[row["category"]]
    return rows


# --- Calculation --------------------------------------------------------------------
def _batch(manufacturer_id, batch_id):
    return query_one(
        "SELECT b.id, b.batch_code, b.status, b.planned_quantity, b.actual_quantity, b.unit, "
        "b.product_id, b.completed_at, p.product_name, p.product_code "
        "FROM production_batches b JOIN products p ON p.id = b.product_id "
        "WHERE b.id = %s AND b.manufacturer_id = %s",
        (batch_id, manufacturer_id),
    )


def breakdown(manufacturer_id, batch_id):
    """The full cost sheet of one batch (None when the batch is not visible)."""
    batch = _batch(manufacturer_id, batch_id)
    if batch is None:
        return None
    lines = query_all(
        "SELECT c.raw_material_id, c.planned_quantity, c.actual_quantity, c.unit, "
        "c.unit_price, c.material_cost, c.deducted_at, m.material_name, m.material_code, "
        "m.unit_price AS current_price FROM production_consumption c "
        "JOIN raw_materials m ON m.id = c.raw_material_id WHERE c.batch_id = %s ORDER BY c.line_no",
        (batch_id,),
    )
    deducted = any(line["deducted_at"] for line in lines)
    for line in lines:
        if line["deducted_at"]:
            line["cost_quantity"] = line["actual_quantity"]
            line["price"] = line["unit_price"]
            line["cost"] = line["material_cost"]
        else:  # estimate from the plan at today's purchase price
            line["cost_quantity"] = line["planned_quantity"]
            line["price"] = line["current_price"]
            line["cost"] = material_cost(line["planned_quantity"], line["current_price"])
    raw_material = money(sum((line["cost"] for line in lines), ZERO))

    by_category = {code: ZERO for code, _ in EXPENSE_CATEGORIES}
    for row in query_all(
        "SELECT category, SUM(amount) AS total FROM production_expenses "
        "WHERE batch_id = %s GROUP BY category", (batch_id,),
    ):
        by_category[row["category"]] = money(row["total"])
    buckets = bucket_lines(batch_id)
    # A packaging expense on an older batch already paid for its buckets.
    buckets_in_expense = by_category["PACKAGING"] > 0
    bucket_cost = ZERO if buckets_in_expense else money(sum((b["cost"] for b in buckets), ZERO))
    paint_cost = money(raw_material + sum(by_category.values(), ZERO))
    total = money(paint_cost + bucket_cost)

    estimate = batch["status"] not in FINAL_STATUSES
    quantity = batch["planned_quantity"] if estimate else (batch["actual_quantity"] or ZERO)
    per_unit = (Decimal(total) / Decimal(quantity)).quantize(UNIT_COST, ROUND_HALF_UP) if quantity else None
    paint_per_unit = (Decimal(paint_cost) / Decimal(quantity)) if quantity else None
    packs = query_all(
        "SELECT id, pack_size, pack_quantity, pack_unit, quantity_produced "
        "FROM finished_goods_inventory WHERE batch_id = %s ORDER BY pack_unit, pack_quantity",
        (batch_id,),
    )
    bucket_price = {b["finished_good_id"]: b for b in buckets}
    for pack in packs:
        size_in_batch_unit = convert(pack["pack_quantity"], pack["pack_unit"], batch["unit"])
        line = bucket_price.get(pack["id"])
        pack["bucket_cost"] = (line["unit_cost"] if line and not buckets_in_expense else ZERO)
        pack["cost_per_pack"] = (money(paint_per_unit * size_in_batch_unit + pack["bucket_cost"])
                                 if paint_per_unit is not None else None)
    shown = [(code, label) for code, label in EXPENSE_CATEGORIES if by_category[code] > 0]
    return {
        "batch": batch,
        "lines": lines,
        "materials_deducted": deducted,
        "estimate": estimate,
        "raw_material_cost": raw_material,
        "expenses": by_category,
        "expense_rows": expenses(batch_id),
        "components": [("Raw materials", raw_material), ("Empty buckets", bucket_cost)] + [
            (label, by_category[code]) for code, label in shown
        ],
        "buckets": buckets,
        "bucket_cost": bucket_cost,
        "buckets_in_expense": buckets_in_expense and bool(buckets),
        "paint_cost": paint_cost,
        "total_cost": total,
        "quantity": quantity,
        "unit": batch["unit"],
        "cost_per_unit": per_unit,
        "paint_cost_per_unit": (money(paint_per_unit) if paint_per_unit is not None else None),
        "packs": packs,
    }


def bucket_lines(batch_id):
    """Empty buckets used to pack a batch, one row per packed lot, at the price
    saved when they were packed."""
    rows = query_all(
        "SELECT pi.finished_good_id, pi.bucket_litres, SUM(pi.buckets) AS buckets, "
        "SUM(pi.buckets * COALESCE(pi.bucket_unit_cost, 0)) AS cost "
        "FROM packaging_run_items pi JOIN packaging_runs r ON r.id = pi.run_id "
        "WHERE r.batch_id = %s GROUP BY pi.finished_good_id, pi.bucket_litres "
        "ORDER BY pi.bucket_litres", (batch_id,),
    )
    for row in rows:
        row["buckets"] = int(row["buckets"])
        row["cost"] = money(row["cost"])
        row["unit_cost"] = money(row["cost"] / row["buckets"]) if row["buckets"] else ZERO
    return rows


def save_cost_record(manufacturer_id, batch_id):
    """Write (or refresh) the historical cost record of a completed or cancelled
    batch. Call inside the transaction that changed its figures."""
    sheet = breakdown(manufacturer_id, batch_id)
    e = sheet["expenses"]
    execute(
        "INSERT INTO production_costs (batch_id, manufacturer_id, raw_material_cost, labour_cost, "
        "electricity_cost, machinery_cost, packaging_cost, other_cost, water_cost, bucket_cost, "
        "total_cost, quantity, unit, cost_per_unit) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "ON DUPLICATE KEY UPDATE raw_material_cost = VALUES(raw_material_cost), "
        "labour_cost = VALUES(labour_cost), electricity_cost = VALUES(electricity_cost), "
        "machinery_cost = VALUES(machinery_cost), packaging_cost = VALUES(packaging_cost), "
        "other_cost = VALUES(other_cost), water_cost = VALUES(water_cost), "
        "bucket_cost = VALUES(bucket_cost), total_cost = VALUES(total_cost), "
        "quantity = VALUES(quantity), unit = VALUES(unit), cost_per_unit = VALUES(cost_per_unit), "
        "calculated_at = CURRENT_TIMESTAMP",
        (batch_id, manufacturer_id, sheet["raw_material_cost"], e["LABOUR"], e["ELECTRICITY"],
         e["MACHINERY"], e["PACKAGING"], e["OTHER"], e["WATER"], sheet["bucket_cost"],
         sheet["total_cost"], sheet["quantity"],
         sheet["unit"], sheet["cost_per_unit"]),
    )


# --- Reports ------------------------------------------------------------------------
COST_FIELDS = ("raw_material_cost", "bucket_cost", "labour_cost", "electricity_cost",
               "water_cost", "machinery_cost", "packaging_cost", "other_cost", "total_cost")


def batch_costs(manufacturer_id, q="", status="", product_id=None, date_from=None, date_to=None):
    """Batch-wise costs: recorded figures for completed/cancelled batches."""
    sql = (
        "SELECT b.id, b.batch_code, b.status, b.planned_quantity, b.actual_quantity, b.unit, "
        "b.completed_at, b.cancelled_at, b.created_at, p.product_name, p.product_code, "
        "c.raw_material_cost, c.labour_cost, c.electricity_cost, c.machinery_cost, "
        "c.packaging_cost, c.other_cost, c.water_cost, c.bucket_cost, c.total_cost, "
        "c.cost_per_unit, "
        "(SELECT COALESCE(SUM(e.amount), 0) FROM production_expenses e WHERE e.batch_id = b.id) "
        "AS expenses_entered "
        "FROM production_batches b JOIN products p ON p.id = b.product_id "
        "LEFT JOIN production_costs c ON c.batch_id = b.id WHERE b.manufacturer_id = %s"
    )
    params = [manufacturer_id]
    if q:
        sql += " AND (b.batch_code LIKE %s OR p.product_name LIKE %s OR p.product_code LIKE %s)"
        params.extend([like_pattern(q)] * 3)
    if status:
        sql += " AND b.status = %s"
        params.append(status)
    if product_id:
        sql += " AND b.product_id = %s"
        params.append(product_id)
    if date_from:
        sql += " AND b.completed_at >= %s"
        params.append(date_from)
    if date_to:
        sql += " AND b.completed_at < DATE_ADD(%s, INTERVAL 1 DAY)"
        params.append(date_to)
    sql += " ORDER BY COALESCE(b.completed_at, b.created_at) DESC, b.id DESC"
    return query_all(sql, params)


def report(manufacturer_id, date_from=None, date_to=None):
    """Completed-batch cost report: totals, per month and per product."""
    where = "c.manufacturer_id = %s AND b.status = 'COMPLETED'"
    params = [manufacturer_id]
    if date_from:
        where += " AND b.completed_at >= %s"
        params.append(date_from)
    if date_to:
        where += " AND b.completed_at < DATE_ADD(%s, INTERVAL 1 DAY)"
        params.append(date_to)
    base = (
        "FROM production_costs c JOIN production_batches b ON b.id = c.batch_id "
        f"JOIN products p ON p.id = b.product_id WHERE {where}"
    )
    sums = ", ".join(f"COALESCE(SUM(c.{f}), 0) AS {f}" for f in COST_FIELDS)
    totals = query_one(f"SELECT COUNT(*) AS batches, {sums} {base}", params)
    monthly = query_all(
        f"SELECT DATE_FORMAT(b.completed_at, '%%Y-%%m') AS month, COUNT(*) AS batches, {sums} "
        f"{base} GROUP BY month ORDER BY month",
        params,
    )
    # Quantities of one product may be recorded in L or ml: convert to the
    # product's own unit before adding them up.
    per_batch = query_all(
        "SELECT b.product_id, p.product_name, p.product_code, p.unit AS product_unit, "
        f"c.quantity, c.unit, c.total_cost, c.raw_material_cost {base} "
        "ORDER BY p.product_name",
        params,
    )
    products = {}
    for row in per_batch:
        entry = products.setdefault(row["product_id"], {
            "product_id": row["product_id"], "product_name": row["product_name"],
            "product_code": row["product_code"], "unit": row["product_unit"],
            "batches": 0, "quantity": ZERO, "total_cost": ZERO, "raw_material_cost": ZERO,
        })
        entry["batches"] += 1
        entry["quantity"] += convert(row["quantity"], row["unit"], row["product_unit"])
        entry["total_cost"] += row["total_cost"]
        entry["raw_material_cost"] += row["raw_material_cost"]
    by_product = []
    for entry in products.values():
        entry["quantity"] = entry["quantity"].quantize(Decimal("0.001"))
        entry["average_cost_per_unit"] = (
            (entry["total_cost"] / entry["quantity"]).quantize(UNIT_COST, ROUND_HALF_UP)
            if entry["quantity"] else None
        )
        by_product.append(entry)
    by_product.sort(key=lambda e: e["total_cost"], reverse=True)
    lost = query_one(
        "SELECT COUNT(*) AS batches, COALESCE(SUM(c.total_cost), 0) AS total_cost "
        "FROM production_costs c JOIN production_batches b ON b.id = c.batch_id "
        "WHERE c.manufacturer_id = %s AND b.status = 'CANCELLED' AND c.total_cost > 0",
        (manufacturer_id,),
    )
    return {
        "totals": totals,
        "components": [("Raw materials", totals["raw_material_cost"]),
                       ("Empty buckets", totals["bucket_cost"])] + [
            (label, totals[COST_COLUMNS[code]]) for code, label in EXPENSE_CATEGORIES
            if totals[COST_COLUMNS[code]] > 0
        ],
        "monthly": monthly,
        "by_product": by_product,
        "cancelled": lost,
    }


def stats(manufacturer_id):
    row = query_one(
        "SELECT COALESCE(SUM(c.total_cost), 0) AS total, COUNT(*) AS batches "
        "FROM production_costs c JOIN production_batches b ON b.id = c.batch_id "
        "WHERE c.manufacturer_id = %s AND b.status = 'COMPLETED'",
        (manufacturer_id,),
    )
    return {"total_production_cost": money(row["total"]), "costed_batches": int(row["batches"])}


# --- Pages ---------------------------------------------------------------------------
def _as_int(value):
    text = str(value or "").strip()
    return int(text) if text.isdigit() and len(text) < 10 else None


def _dates(source):
    date_from, e1 = parse_date(source.get("from"))
    date_to, e2 = parse_date(source.get("to"))
    errors = {k: m for k, m in (("from", e1), ("to", e2)) if m}
    if date_from and date_to and date_from > date_to:
        errors["to"] = "The end date must be on or after the start date."
    return date_from, date_to, errors


@costs_bp.route("")
@role_required(ROLE_MANUFACTURER)
def index():
    mine = owner_id()
    q = search_text(request.args)
    status = request.args.get("status", "").upper()
    if status not in ("PLANNED", "DRAFT", "IN_PROGRESS", "COMPLETED", "CANCELLED"):
        status = ""
    product_id = _as_int(request.args.get("product_id"))
    return render_template(
        "costs/list.html",
        rows=batch_costs(mine, q, status, product_id),
        q=q, status=status, product_id=product_id,
        products=query_all("SELECT id, product_name FROM products WHERE manufacturer_id = %s "
                           "ORDER BY product_name", (mine,)),
        summary=stats(mine),
    )


@costs_bp.route("/batches/<int:batch_id>")
@role_required(ROLE_MANUFACTURER)
def batch(batch_id):
    """A batch's cost sheet: raw material and bucket costs (read-only). Labour,
    electricity and water are entered in Operating Expenses."""
    sheet = breakdown(owner_id(), batch_id)
    if sheet is None:
        abort(404)
    return render_template("costs/batch.html", sheet=sheet)


@costs_bp.route("/expenses/<int:expense_id>/delete", methods=["POST"])
@role_required(ROLE_MANUFACTURER)
def remove_expense(expense_id):
    try:
        batch_id = delete_expense(owner_id(), owner_id(), expense_id)
    except CatalogError:
        abort(404)
    flash("The expense has been removed and the batch cost recalculated.", "success")
    return redirect(url_for("costs.batch", batch_id=batch_id))


@costs_bp.route("/reports")
@role_required(ROLE_MANUFACTURER)
def reports():
    mine = owner_id()
    date_from, date_to, errors = _dates(request.args)
    data = report(mine, None if errors else date_from, None if errors else date_to)
    return render_template(
        "costs/reports.html", report=data, errors=errors,
        date_from=request.args.get("from", ""), date_to=request.args.get("to", ""),
    ), (400 if errors else 200)

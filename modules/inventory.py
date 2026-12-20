"""Phase 4 - Inventory Management.

Two kinds of stock:

* Raw material inventory - ``raw_materials.current_stock``. From Phase 4 on,
  every change is written to the movement history (``inventory_transactions``)
  together with the balance after the change, the user and the time.
* Finished goods inventory - ``finished_goods_inventory``: one lot per
  production batch and pack size, counted in packs. A lot is created only when
  a batch is completed. ``produced = available + reserved + dispatched`` always
  holds (a CHECK constraint enforces it), so later order reservation and
  dispatch (Phase 6) only move packs between those columns via the service
  functions below.

Stock never goes below zero: changes run in a transaction on a row locked with
SELECT ... FOR UPDATE, are checked before they are written, and the database
CHECK constraints refuse a negative balance as a last line of defence.
"""
from decimal import Decimal

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from database.db import execute, query_all, query_one, transaction
from modules.catalog_common import (
    expiry_counts,
    expiry_filter,
    keep_expiry,
    CatalogError,
    Validator,
    fmt_quantity,
    like_pattern,
    owner_id,
    round_quantity,
    search_text,
    totals_by_dimension,
)
from modules.role_management import ROLE_MANUFACTURER, role_required

inventory_bp = Blueprint("inventory", __name__, url_prefix="/manufacturer/inventory")

RAW_MATERIAL, FINISHED_GOOD = "RAW_MATERIAL", "FINISHED_GOOD"
PACK_UNIT = "packs"

# movement type -> (label, Bootstrap icon)
MOVEMENT_TYPES = {
    "OPENING": ("Opening stock", "box-arrow-in-down"),
    "STOCK_EDIT": ("Stock figure edited", "pencil"),
    "ADJUSTMENT_IN": ("Adjustment (added)", "plus-circle"),
    "ADJUSTMENT_OUT": ("Adjustment (removed)", "dash-circle"),
    "PRODUCTION_CONSUMPTION": ("Used in production", "gear-wide-connected"),
    "PRODUCTION_OUTPUT": ("Produced", "box-seam"),
    "RESERVATION": ("Reserved", "lock"),
    "RESERVATION_RELEASE": ("Reservation released", "unlock"),
    "DISPATCH": ("Dispatched", "truck"),
    "PURCHASE": ("Purchase", "cart-plus"),
    "RETURN": ("Returned by dealer", "arrow-return-left"),
}
# Movement types that bring raw material into stock (purchases and the stock
# a material starts with), and the plain correction types.
RAW_MATERIAL_MOVEMENTS = ("PURCHASE", "OPENING", "STOCK_EDIT", "ADJUSTMENT_IN",
                          "ADJUSTMENT_OUT", "PRODUCTION_CONSUMPTION")
ADJUSTMENT_DIRECTIONS = {"IN": "ADJUSTMENT_IN", "OUT": "ADJUSTMENT_OUT"}
REASON_MAX = 255
MOVEMENTS_PAGE_SIZE = 50


# --- Movement history ---------------------------------------------------------------
def record_movement(manufacturer_id, user_id, item_type, movement_type, change,
                    balance_after, unit, *, raw_material_id=None, finished_good_id=None,
                    batch_id=None, reason=None):
    """Append one row to the stock movement history (call inside a transaction)."""
    execute(
        "INSERT INTO inventory_transactions (manufacturer_id, item_type, raw_material_id, "
        "finished_good_id, movement_type, quantity_change, balance_after, unit, batch_id, "
        "reason, performed_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (manufacturer_id, item_type, raw_material_id, finished_good_id, movement_type,
         change, balance_after, unit, batch_id, (reason or None) and reason[:REASON_MAX],
         user_id),
    )


def lock_materials(manufacturer_id, material_ids):
    """Lock raw material rows (in id order, so concurrent work cannot deadlock)
    and return them by id."""
    ids = sorted(set(material_ids))
    if not ids:
        return {}
    rows = query_all(
        "SELECT id, material_name, material_code, unit, current_stock, unit_price, status "
        f"FROM raw_materials WHERE manufacturer_id = %s AND id IN ({', '.join(['%s'] * len(ids))}) "
        "ORDER BY id FOR UPDATE",
        (manufacturer_id, *ids),
    )
    return {r["id"]: r for r in rows}


def change_material_stock(manufacturer_id, user_id, material, change, movement_type,
                          batch_id=None, reason=None):
    """Apply a signed change to a locked material row and record the movement.

    ``material`` must come from :func:`lock_materials` in the same transaction.
    Raises CatalogError rather than letting stock fall below zero.
    """
    change = round_quantity(change)
    new_balance = Decimal(material["current_stock"]) + change
    if new_balance < 0:
        raise CatalogError(
            f"Not enough {material['material_name']} in stock: "
            f"{fmt_quantity(material['current_stock'])} {material['unit']} available, "
            f"{fmt_quantity(-change)} {material['unit']} needed.",
            field="stock",
        )
    affected, _ = execute(
        "UPDATE raw_materials SET current_stock = current_stock + %s "
        "WHERE id = %s AND manufacturer_id = %s AND current_stock + %s >= 0",
        (change, material["id"], manufacturer_id, change),
    )
    if affected != 1:  # guarded update: never negative, even if a check was bypassed
        raise CatalogError(f"Not enough {material['material_name']} in stock.", field="stock")
    material["current_stock"] = new_balance
    record_movement(
        manufacturer_id, user_id, RAW_MATERIAL, movement_type, change, new_balance,
        material["unit"], raw_material_id=material["id"], batch_id=batch_id, reason=reason,
    )
    return new_balance


# --- Raw material adjustments ----------------------------------------------------------
def validate_adjustment(source):
    v = Validator(source)
    direction = v.raw("direction").upper()
    if direction not in ADJUSTMENT_DIRECTIONS:
        v.error("direction", "Choose whether stock is added or removed.")
    v.data["direction"] = direction
    v.quantity("quantity", "Adjustment quantity", positive=True)
    v.text("reason", "Reason", REASON_MAX)
    return v


def adjust_raw_material(manufacturer_id, user_id, material_id, direction, quantity, reason):
    """Record an authorised stock correction (count difference, damage, receipt...)."""
    with transaction():
        material = lock_materials(manufacturer_id, [material_id]).get(material_id)
        if material is None:
            raise CatalogError("Raw material not found.", http_status=404)
        change = quantity if direction == "IN" else -quantity
        if direction == "OUT" and quantity > material["current_stock"]:
            raise CatalogError(
                f"Cannot remove {fmt_quantity(quantity)} {material['unit']}: only "
                f"{fmt_quantity(material['current_stock'])} {material['unit']} is in stock. "
                "Stock cannot become negative.",
                field="quantity",
            )
        return change_material_stock(
            manufacturer_id, user_id, material, change,
            ADJUSTMENT_DIRECTIONS[direction], reason=reason,
        )


# --- Raw material purchases ------------------------------------------------------------
SUPPLIER_MAX, REFERENCE_MAX = 150, 60


def validate_purchase(source):
    v = Validator(source)
    v.quantity("quantity", "Quantity purchased", positive=True)
    v.price("unit_price", "Unit price paid", required=False)
    v.text("supplier_name", "Supplier", SUPPLIER_MAX)
    v.text("reference", "Invoice or reference", REFERENCE_MAX, required=False)
    return v


def record_purchase(manufacturer_id, user_id, material_id, quantity, supplier_name,
                    unit_price=None, reference=None):
    """Add purchased stock to a raw material and record it in the movement history.

    A unit price, when given, becomes the material's current purchase price (used
    to cost later production). Returns the new stock balance.
    """
    with transaction():
        material = lock_materials(manufacturer_id, [material_id]).get(material_id)
        if material is None:
            raise CatalogError("Raw material not found.", http_status=404)
        if material["status"] != "ACTIVE":
            raise CatalogError(f"{material['material_name']} is inactive. Activate it before "
                               "recording a purchase.", field="quantity")
        reason = f"Purchased from {supplier_name}"
        if unit_price is not None:
            reason += f" at ₹{unit_price:,.2f} per {material['unit']}"
            execute("UPDATE raw_materials SET unit_price = %s WHERE id = %s AND manufacturer_id = %s",
                    (unit_price, material_id, manufacturer_id))
        if reference:
            reason += f" (ref. {reference})"
        return change_material_stock(manufacturer_id, user_id, material, quantity, "PURCHASE",
                                     reason=reason)


# --- Finished goods: future order reservation and dispatch (Phase 6) --------------------
def _lock_lot(manufacturer_id, lot_id):
    lot = query_one(
        "SELECT * FROM finished_goods_inventory WHERE id = %s AND manufacturer_id = %s FOR UPDATE",
        (lot_id, manufacturer_id),
    )
    if lot is None:
        raise CatalogError("Finished goods lot not found.", http_status=404)
    return lot


def _packs(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CatalogError("The number of packs must be a whole number above zero.",
                           field="packs", http_status=400)
    return value


def _move_packs(manufacturer_id, user_id, lot_id, packs, movement_type, column_from,
                column_to, reason):
    packs = _packs(packs)
    with transaction():
        lot = _lock_lot(manufacturer_id, lot_id)
        if packs > lot[column_from]:
            raise CatalogError(
                f"Only {lot[column_from]} pack{'s' if lot[column_from] != 1 else ''} "
                f"of {lot['pack_size']} {'are' if lot[column_from] != 1 else 'is'} "
                f"{column_from.replace('quantity_', '')}.",
                field="packs",
            )
        execute(
            f"UPDATE finished_goods_inventory SET {column_from} = {column_from} - %s, "
            f"{column_to} = {column_to} + %s WHERE id = %s",
            (packs, packs, lot_id),
        )
        available = lot["quantity_available"] + (
            packs if column_to == "quantity_available" else
            -packs if column_from == "quantity_available" else 0
        )
        record_movement(
            manufacturer_id, user_id, FINISHED_GOOD, movement_type,
            packs if column_to == "quantity_available" else -packs, available, PACK_UNIT,
            finished_good_id=lot_id, batch_id=lot["batch_id"], reason=reason,
        )
    return get_lot(manufacturer_id, lot_id)


def reserve_finished_goods(manufacturer_id, user_id, lot_id, packs, reason=None):
    """Hold available packs for an order: available -> reserved."""
    return _move_packs(manufacturer_id, user_id, lot_id, packs, "RESERVATION",
                       "quantity_available", "quantity_reserved", reason)


def release_reservation(manufacturer_id, user_id, lot_id, packs, reason=None):
    """Return reserved packs to stock: reserved -> available."""
    return _move_packs(manufacturer_id, user_id, lot_id, packs, "RESERVATION_RELEASE",
                       "quantity_reserved", "quantity_available", reason)


def dispatch_finished_goods(manufacturer_id, user_id, lot_id, packs, reason=None):
    """Ship reserved packs: reserved -> dispatched (they leave the warehouse)."""
    return _move_packs(manufacturer_id, user_id, lot_id, packs, "DISPATCH",
                       "quantity_reserved", "quantity_dispatched", reason)


# --- Queries ---------------------------------------------------------------------------------
RAW_INVENTORY_SQL = (
    "SELECT m.id, m.material_code, m.material_name, m.category, m.unit, m.opening_stock, "
    "m.current_stock, m.minimum_stock, m.unit_price, m.supplier_name, m.status, "
    "(m.status = 'ACTIVE' AND m.minimum_stock > 0 AND m.current_stock <= m.minimum_stock) AS low_stock, "
    "COALESCE((SELECT -SUM(t.quantity_change) FROM inventory_transactions t "
    "  WHERE t.raw_material_id = m.id AND t.movement_type = 'PRODUCTION_CONSUMPTION'), 0) AS consumed, "
    "COALESCE((SELECT SUM(c.planned_quantity) FROM production_consumption c "
    "  JOIN production_batches b ON b.id = c.batch_id "
    "  WHERE c.raw_material_id = m.id AND b.status = 'IN_PROGRESS'), 0) AS committed "
    "FROM raw_materials m WHERE m.manufacturer_id = %s"
)


def raw_material_inventory(manufacturer_id, q="", category="", low_only=False, material_id=None):
    """Stock of each material: current, consumed by production so far, committed
    to batches in progress, and what is left free for new batches."""
    sql, params = RAW_INVENTORY_SQL, [manufacturer_id]
    if material_id:
        sql += " AND m.id = %s"
        params.append(material_id)
    if q:
        sql += " AND (m.material_name LIKE %s OR m.material_code LIKE %s)"
        params.extend([like_pattern(q)] * 2)
    if category:
        sql += " AND m.category = %s"
        params.append(category)
    if low_only:
        sql += " AND m.status = 'ACTIVE' AND m.minimum_stock > 0 AND m.current_stock <= m.minimum_stock"
    sql += " ORDER BY m.material_name, m.id"
    rows = query_all(sql, params)
    for row in rows:
        row["low_stock"] = bool(row["low_stock"])
        row["free"] = max(Decimal(row["current_stock"]) - Decimal(row["committed"]), Decimal("0"))
    return rows


LOT_SQL = (
    "SELECT g.*, p.product_name, p.product_code, p.unit AS product_unit, "
    "b.batch_code, b.status AS batch_status, b.expiry_date "
    "FROM finished_goods_inventory g JOIN products p ON p.id = g.product_id "
    "JOIN production_batches b ON b.id = g.batch_id WHERE g.manufacturer_id = %s"
)


def get_lot(manufacturer_id, lot_id):
    return query_one(LOT_SQL + " AND g.id = %s", (manufacturer_id, lot_id))


def finished_goods_lots(manufacturer_id, product_id=None, batch_id=None, q="", in_stock_only=False):
    sql, params = LOT_SQL, [manufacturer_id]
    if product_id:
        sql += " AND g.product_id = %s"
        params.append(product_id)
    if batch_id:
        sql += " AND g.batch_id = %s"
        params.append(batch_id)
    if q:
        sql += " AND (p.product_name LIKE %s OR p.product_code LIKE %s OR b.batch_code LIKE %s)"
        params.extend([like_pattern(q)] * 3)
    if in_stock_only:
        sql += " AND g.quantity_available > 0"
    sql += " ORDER BY g.manufactured_at DESC, g.id DESC"
    return query_all(sql, params)


def finished_goods_summary(manufacturer_id, product_id=None, q=""):
    """Stock per product and pack size, all batches together."""
    sql = (
        "SELECT g.product_id, p.product_name, p.product_code, g.pack_size, g.pack_quantity, "
        "g.pack_unit, COUNT(*) AS lots, SUM(g.quantity_produced) AS produced, "
        "SUM(g.quantity_available) AS available, SUM(g.quantity_reserved) AS reserved, "
        "SUM(g.quantity_dispatched) AS dispatched, MAX(g.manufactured_at) AS last_manufactured "
        "FROM finished_goods_inventory g JOIN products p ON p.id = g.product_id "
        "WHERE g.manufacturer_id = %s"
    )
    params = [manufacturer_id]
    if product_id:
        sql += " AND g.product_id = %s"
        params.append(product_id)
    if q:
        sql += " AND (p.product_name LIKE %s OR p.product_code LIKE %s)"
        params.extend([like_pattern(q)] * 2)
    sql += (" GROUP BY g.product_id, p.product_name, p.product_code, g.pack_size, "
            "g.pack_quantity, g.pack_unit ORDER BY p.product_name, g.pack_unit, g.pack_quantity")
    rows = query_all(sql, params)
    for row in rows:
        for key in ("lots", "produced", "available", "reserved", "dispatched"):
            row[key] = int(row[key])
        row["available_volume"] = round_quantity(Decimal(row["pack_quantity"]) * row["available"])
    return rows


def movements(manufacturer_id, *, item_type="", movement_type="", raw_material_id=None,
              product_id=None, batch_id=None, q="", limit=MOVEMENTS_PAGE_SIZE, offset=0):
    """Stock movement history, newest first. Returns (rows, total)."""
    where, params = ["t.manufacturer_id = %s"], [manufacturer_id]
    if item_type in (RAW_MATERIAL, FINISHED_GOOD):
        where.append("t.item_type = %s")
        params.append(item_type)
    if movement_type in MOVEMENT_TYPES:
        where.append("t.movement_type = %s")
        params.append(movement_type)
    if raw_material_id:
        where.append("t.raw_material_id = %s")
        params.append(raw_material_id)
    if product_id:
        where.append("g.product_id = %s")
        params.append(product_id)
    if batch_id:
        where.append("t.batch_id = %s")
        params.append(batch_id)
    if q:
        where.append("(m.material_name LIKE %s OR m.material_code LIKE %s OR p.product_name LIKE %s "
                     "OR b.batch_code LIKE %s OR t.reason LIKE %s)")
        params.extend([like_pattern(q)] * 5)
    joins = (
        "FROM inventory_transactions t "
        "LEFT JOIN raw_materials m ON m.id = t.raw_material_id "
        "LEFT JOIN finished_goods_inventory g ON g.id = t.finished_good_id "
        "LEFT JOIN products p ON p.id = g.product_id "
        "LEFT JOIN production_batches b ON b.id = t.batch_id "
        "LEFT JOIN users u ON u.id = t.performed_by "
        f"WHERE {' AND '.join(where)}"
    )
    total = query_one(f"SELECT COUNT(*) AS n {joins}", params)["n"]
    rows = query_all(
        "SELECT t.id, t.item_type, t.raw_material_id, t.finished_good_id, t.movement_type, "
        "t.quantity_change, t.balance_after, t.unit, t.batch_id, t.reason, t.created_at, "
        "m.material_name, m.material_code, p.product_name, g.pack_size, g.product_id, "
        "b.batch_code, u.full_name AS performed_by_name "
        f"{joins} ORDER BY t.created_at DESC, t.id DESC LIMIT %s OFFSET %s",
        (*params, limit, offset),
    )
    for row in rows:
        row["label"], row["icon"] = MOVEMENT_TYPES[row["movement_type"]]
    return rows, total


def stats(manufacturer_id):
    """Inventory figures for the dashboard. Stock is totalled per kind of unit."""
    materials = query_all(
        "SELECT current_stock, unit FROM raw_materials WHERE manufacturer_id = %s AND status = 'ACTIVE'",
        (manufacturer_id,),
    )
    goods = query_all(
        "SELECT quantity_available, quantity_reserved, pack_quantity, pack_unit "
        "FROM finished_goods_inventory WHERE manufacturer_id = %s",
        (manufacturer_id,),
    )
    return {
        "raw_material_stock": totals_by_dimension(
            (m["current_stock"], m["unit"]) for m in materials
        ),
        "finished_goods_packs": sum(g["quantity_available"] for g in goods),
        "finished_goods_reserved": sum(g["quantity_reserved"] for g in goods),
        "finished_goods_stock": totals_by_dimension(
            (Decimal(g["pack_quantity"]) * g["quantity_available"], g["pack_unit"])
            for g in goods if g["quantity_available"]
        ),
    }


def stock_text(totals):
    """[('kg', 35), ('L', 60)] -> '35 kg + 60 L' ('0' when empty)."""
    if not totals:
        return "0"
    return " + ".join(f"{fmt_quantity(qty)} {unit}" for unit, qty in totals)




# --- Pages ---------------------------------------------------------------------------------
def _as_int(value):
    text = str(value or "").strip()
    return int(text) if text.isdigit() and len(text) < 10 else None


def _products(manufacturer_id):
    return query_all(
        "SELECT id, product_name, product_code FROM products WHERE manufacturer_id = %s "
        "ORDER BY product_name", (manufacturer_id,),
    )


@inventory_bp.route("")
@role_required(ROLE_MANUFACTURER)
def index():
    """Inventory opens on its first tab, the raw material stock."""
    return redirect(url_for("inventory.raw_materials_stock"))


@inventory_bp.route("/raw-materials")
@role_required(ROLE_MANUFACTURER)
def raw_materials_stock():
    from modules.raw_materials import categories

    mine = owner_id()
    q = search_text(request.args)
    all_categories = categories(mine)
    category = request.args.get("category", "").strip()
    if category not in all_categories:
        category = ""
    low_only = request.args.get("stock") == "low"
    return render_template(
        "inventory/raw_materials.html",
        materials=raw_material_inventory(mine, q, category, low_only),
        low_count=len(raw_material_inventory(mine, low_only=True)),
        q=q, category=category, categories=all_categories, low_only=low_only,
    )


def _stock_form(material_id, template, defaults, validate, save, success):
    """Shared page for the two stock forms (purchase, adjustment): the form on the
    left, the material's stock position and recent movements on the right."""
    mine = owner_id()
    rows = raw_material_inventory(mine, material_id=material_id)
    if not rows:
        abort(404)
    material = rows[0]
    form, errors = defaults(material), {}
    if request.method == "POST":
        form = request.form.to_dict()
        v = validate(request.form)
        errors = v.errors
        if not errors:
            try:
                balance = save(mine, material, v.data)
            except CatalogError as exc:
                if exc.http_status == 404:
                    abort(404)
                errors = {exc.field or "quantity": exc.message}
            else:
                flash(success(material, v.data) + f" New stock: {fmt_quantity(balance)} "
                      f"{material['unit']}.", "success")
                return redirect(url_for("raw_materials.detail", material_id=material_id))
        flash("Please correct the highlighted fields and try again.", "danger")
    history, _ = movements(mine, raw_material_id=material_id, limit=8)
    return render_template(
        template, material=material, form=form, errors=errors, history=history,
    ), (400 if errors else 200)


@inventory_bp.route("/raw-materials/<int:material_id>/purchase", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def purchase(material_id):
    return _stock_form(
        material_id, "inventory/purchase.html",
        lambda m: {"supplier_name": m["supplier_name"], "unit_price": f"{m['unit_price']:f}"},
        validate_purchase,
        lambda mine, m, d: record_purchase(mine, mine, m["id"], d["quantity"], d["supplier_name"],
                                           d["unit_price"], d["reference"]),
        lambda m, d: f"Purchase of {fmt_quantity(d['quantity'])} {m['unit']} of "
                     f"{m['material_name']} recorded.",
    )


@inventory_bp.route("/raw-materials/<int:material_id>/adjust", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def adjust(material_id):
    return _stock_form(
        material_id, "inventory/adjust.html", lambda m: {"direction": "IN"},
        validate_adjustment,
        lambda mine, m, d: adjust_raw_material(mine, mine, m["id"], d["direction"],
                                               d["quantity"], d["reason"]),
        lambda m, d: f"Stock of {m['material_name']} adjusted.",
    )


@inventory_bp.route("/finished-goods")
@role_required(ROLE_MANUFACTURER)
def finished_goods():
    mine = owner_id()
    q = search_text(request.args)
    product_id = _as_int(request.args.get("product_id"))
    expiry = expiry_filter(request.args)
    lots = finished_goods_lots(mine, product_id=product_id, q=q)
    from modules import packaging  # paint produced but not yet filled into buckets

    unpacked = [b for b in packaging.completed_batches(mine, product_id) if b["unpacked_l"] > 0
                and (not q or q.lower() in f"{b['batch_code']} {b['product_name']} "
                                           f"{b['product_code']}".lower())]
    return render_template(
        "inventory/finished_goods.html", unpacked=unpacked,
        summary=finished_goods_summary(mine, product_id, q),
        lots=keep_expiry(lots, expiry), expiry=expiry,
        expiry_counts=expiry_counts(lots, stock_key="quantity_available"),
        products=_products(mine),
        product_id=product_id, q=q,
    )


@inventory_bp.route("/movements")
@role_required(ROLE_MANUFACTURER)
def movements_page():
    mine = owner_id()
    q = search_text(request.args)
    item_type = request.args.get("item_type", "")
    movement_type = request.args.get("type", "")
    material_id = _as_int(request.args.get("material_id"))
    batch_id = _as_int(request.args.get("batch_id"))
    page = max(_as_int(request.args.get("page")) or 1, 1)
    rows, total = movements(
        mine, item_type=item_type, movement_type=movement_type, raw_material_id=material_id,
        batch_id=batch_id, q=q, offset=(page - 1) * MOVEMENTS_PAGE_SIZE,
    )
    pages = max((total + MOVEMENTS_PAGE_SIZE - 1) // MOVEMENTS_PAGE_SIZE, 1)
    return render_template(
        "inventory/movements.html",
        rows=rows, total=total, page=page, pages=pages, q=q,
        item_type=item_type if item_type in (RAW_MATERIAL, FINISHED_GOOD) else "",
        movement_type=movement_type if movement_type in MOVEMENT_TYPES else "",
        material_id=material_id, batch_id=batch_id,
        movement_types=MOVEMENT_TYPES,
        materials=query_all(
            "SELECT id, material_name, material_code FROM raw_materials "
            "WHERE manufacturer_id = %s ORDER BY material_name", (mine,),
        ),
    )

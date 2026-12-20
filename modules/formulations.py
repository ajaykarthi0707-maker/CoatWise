"""Phase 3 - Formulation Management.

A formulation is the recipe for one product: the raw materials and quantities
needed for a reference batch (for example 100 L of paint).

Versions: every saved recipe is kept. Editing a formulation saves the changes
as a new version of the same product; earlier versions stay unchanged because
past production batches refer to them. At most one version of a product is
ACTIVE at any time. The screens show one *current* formulation per product
(the active version, or the latest one if none is active); older versions
stay reachable from the batches that used them and through the REST API.

Units: each ingredient is measured in a unit of the same kind (mass, volume or
count) as its raw material, and the batch in a unit of the same kind as the
product. Totals are reported per kind and never mix, say, kilograms and litres.

Nothing here touches raw material stock; production arrives in Phase 4.
"""
from decimal import Decimal

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from database.db import execute, query_all, query_one, transaction
from modules.catalog_common import (
    BASE_UNIT,
    MAX_QUANTITY,
    QUANTITY_PLACES,
    RECORD_STATUSES,
    STATUS_ACTIVE,
    STATUS_INACTIVE,
    UNIT_CHOICES,
    UNITS,
    Validator,
    compatible,
    convert,
    dimension,
    like_pattern,
    normalize_unit,
    owner_id,
    parse_number,
    round_quantity,
    search_text,
    status_filter,
    totals_by_dimension,
)
from modules.role_management import ROLE_MANUFACTURER, role_required

formulations_bp = Blueprint(
    "formulations", __name__, url_prefix="/manufacturer/formulations"
)

MAX_INGREDIENTS = 50

COLUMNS = (
    "f.id, f.manufacturer_id, f.product_id, f.formulation_name, f.version_number, "
    "f.batch_quantity, f.batch_unit, f.status, f.created_at, f.updated_at, "
    "p.product_name, p.product_code, p.unit AS product_unit"
)
_FROM = "FROM formulations f JOIN products p ON p.id = f.product_id"


# --- Validation ------------------------------------------------------------------
def _as_int(value):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def ingredient_rows_from_form(form):
    """The ingredient table of the HTML form as a list of dicts (blank rows dropped)."""
    rows = zip(
        form.getlist("item_material"),
        form.getlist("item_quantity"),
        form.getlist("item_unit"),
    )
    return [
        {"raw_material_id": m, "quantity": q, "unit": u}
        for m, q, u in rows
        if str(m).strip() or str(q).strip()
    ]


def validate(source, items, manufacturer_id, product=None):
    """Validate a formulation and its ingredient rows.

    ``product`` is given when saving a new version (the product cannot change);
    otherwise ``product_id`` is read from ``source`` and must be one of the
    manufacturer's own products. ``v.data['items']`` holds the cleaned rows.
    """
    v = Validator(source)

    if product is None:
        product_id = _as_int(source.get("product_id"))
        product = product_id and query_one(
            "SELECT id, product_name, unit FROM products WHERE id = %s AND manufacturer_id = %s",
            (product_id, manufacturer_id),
        )
        if not product:
            v.error("product_id", "Choose one of your products.")
    v.data["product"] = product or None
    v.data["product_id"] = product["id"] if product else None

    v.text("formulation_name", "Formulation name", 150)
    v.quantity("batch_quantity", "Batch reference quantity", positive=True)
    batch_unit = v.unit("batch_unit", "Batch unit")
    if batch_unit and product and not compatible(batch_unit, product["unit"]):
        v.error(
            "batch_unit",
            f"The batch must be measured like the product ({product['unit']}); "
            f"{batch_unit} is a different kind of unit.",
        )
    v.status()
    v.data["items"] = _validate_items(v, items, manufacturer_id)
    return v


def _validate_items(v, items, manufacturer_id):
    if not isinstance(items, list):
        v.error("items", "Ingredients must be a list.")
        return []
    if not items:
        v.error("items", "Add at least one ingredient.")
        return []
    if len(items) > MAX_INGREDIENTS:
        v.error("items", f"A formulation can have at most {MAX_INGREDIENTS} ingredients.")
        return []

    ids = {_as_int(row.get("raw_material_id")) for row in items if isinstance(row, dict)}
    ids.discard(None)
    materials = {}
    if ids:
        placeholders = ", ".join(["%s"] * len(ids))
        for m in query_all(
            "SELECT id, material_name, unit, status FROM raw_materials "
            f"WHERE manufacturer_id = %s AND id IN ({placeholders})",
            (manufacturer_id, *ids),
        ):
            materials[m["id"]] = m

    cleaned, seen = [], set()
    for index, row in enumerate(items):
        key = f"items.{index}"
        if not isinstance(row, dict):
            v.error(key, "Each ingredient needs a raw material, a quantity and a unit.")
            continue
        material = materials.get(_as_int(row.get("raw_material_id")))
        if material is None:
            v.error(key, "Choose one of your raw materials.")
            continue
        name = material["material_name"]
        if material["status"] != STATUS_ACTIVE:
            v.error(key, f"{name} is inactive and cannot be used in a formulation.")
            continue
        if material["id"] in seen:
            v.error(key, f"{name} is listed more than once.")
            continue
        seen.add(material["id"])

        quantity, problem = parse_number(
            row.get("quantity"), f"Quantity of {name}", places=QUANTITY_PLACES,
            maximum=MAX_QUANTITY, positive=True,
        )
        if problem:
            v.error(key, problem)
            continue
        unit = normalize_unit(row.get("unit"))
        if unit is None:
            v.error(key, f"Unit of {name} must be one of: kg, g, L, ml, pcs.")
            continue
        if not compatible(unit, material["unit"]):
            v.error(
                key,
                f"{name} is measured in {material['unit']}; {unit} is not a compatible unit.",
            )
            continue
        cleaned.append(
            {"raw_material_id": material["id"], "quantity": quantity, "unit": unit}
        )
    return cleaned


# --- Data access -------------------------------------------------------------------
# SQL condition (on alias f): f is its product's current formulation.
CURRENT_SQL = (
    "f.id = (SELECT f2.id FROM formulations f2 WHERE f2.product_id = f.product_id "
    "ORDER BY f2.status = 'ACTIVE' DESC, f2.version_number DESC LIMIT 1)"
)


def list_formulations(manufacturer_id, product_id=None, q="", status="", current_only=False):
    sql = (
        f"SELECT {COLUMNS}, "
        "(SELECT COUNT(*) FROM formulation_items i WHERE i.formulation_id = f.id) AS item_count, "
        "(SELECT MAX(f2.version_number) FROM formulations f2 WHERE f2.product_id = f.product_id) "
        "AS latest_version "
        f"{_FROM} WHERE f.manufacturer_id = %s"
    )
    params = [manufacturer_id]
    if product_id:
        sql += " AND f.product_id = %s"
        params.append(product_id)
    if q:
        sql += " AND (f.formulation_name LIKE %s OR p.product_name LIKE %s OR p.product_code LIKE %s)"
        params.extend([like_pattern(q)] * 3)
    if status:
        sql += " AND f.status = %s"
        params.append(status)
    if current_only:
        sql += f" AND {CURRENT_SQL}"
    sql += " ORDER BY p.product_name, f.product_id, f.version_number DESC"
    return query_all(sql, params)


def get_formulation(manufacturer_id, formulation_id):
    return query_one(
        f"SELECT {COLUMNS}, {CURRENT_SQL} AS is_current {_FROM} "
        "WHERE f.id = %s AND f.manufacturer_id = %s",
        (formulation_id, manufacturer_id),
    )


def current_formulation(manufacturer_id, product_id):
    """The product's current formulation (see CURRENT_SQL), or None."""
    return query_one(
        f"SELECT {COLUMNS} {_FROM} WHERE f.manufacturer_id = %s AND f.product_id = %s "
        f"AND {CURRENT_SQL}", (manufacturer_id, product_id),
    )


def get_items(formulation_id):
    return query_all(
        "SELECT i.id, i.raw_material_id, i.quantity, i.unit, i.line_no, "
        "m.material_name, m.material_code, m.unit AS material_unit, "
        "m.current_stock, m.status AS material_status "
        "FROM formulation_items i JOIN raw_materials m ON m.id = i.raw_material_id "
        "WHERE i.formulation_id = %s ORDER BY i.line_no",
        (formulation_id,),
    )


def versions(manufacturer_id, product_id):
    return query_all(
        "SELECT f.id, f.formulation_name, f.version_number, f.batch_quantity, "
        "f.batch_unit, f.status, f.created_at, "
        "(SELECT COUNT(*) FROM formulation_items i WHERE i.formulation_id = f.id) AS item_count "
        "FROM formulations f WHERE f.manufacturer_id = %s AND f.product_id = %s "
        "ORDER BY f.version_number DESC",
        (manufacturer_id, product_id),
    )


def formulations_using_material(manufacturer_id, material_id):
    """Current formulations that use the material."""
    return query_all(
        f"SELECT {COLUMNS}, i.quantity, i.unit {_FROM} "
        "JOIN formulation_items i ON i.formulation_id = f.id "
        f"WHERE f.manufacturer_id = %s AND i.raw_material_id = %s AND {CURRENT_SQL} "
        "ORDER BY p.product_name, f.version_number DESC",
        (manufacturer_id, material_id),
    )


def _save_version(manufacturer_id, data):
    """Insert a new version of ``data['product_id']``'s formulation with its
    ingredients, in one transaction. Returns the new formulation id."""
    product_id = data["product_id"]
    with transaction() as conn, conn.cursor() as cur:
        # Locking the product row serialises version numbering per product.
        cur.execute(
            "SELECT id FROM products WHERE id = %s AND manufacturer_id = %s FOR UPDATE",
            (product_id, manufacturer_id),
        )
        if cur.fetchone() is None:
            raise LookupError("Product not found.")
        cur.execute(
            "SELECT COALESCE(MAX(version_number), 0) + 1 AS next_version "
            "FROM formulations WHERE product_id = %s",
            (product_id,),
        )
        version = cur.fetchone()["next_version"]
        if data["status"] == STATUS_ACTIVE:
            cur.execute(
                "UPDATE formulations SET status = %s WHERE product_id = %s AND status = %s",
                (STATUS_INACTIVE, product_id, STATUS_ACTIVE),
            )
        cur.execute(
            "INSERT INTO formulations (manufacturer_id, product_id, formulation_name, "
            "version_number, batch_quantity, batch_unit, status) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (
                manufacturer_id, product_id, data["formulation_name"], version,
                data["batch_quantity"], data["batch_unit"], data["status"],
            ),
        )
        formulation_id = cur.lastrowid
        for line_no, item in enumerate(data["items"], start=1):
            cur.execute(
                "INSERT INTO formulation_items (formulation_id, manufacturer_id, "
                "raw_material_id, quantity, unit, line_no) VALUES (%s, %s, %s, %s, %s, %s)",
                (
                    formulation_id, manufacturer_id, item["raw_material_id"],
                    item["quantity"], item["unit"], line_no,
                ),
            )
    return formulation_id


def create_formulation(manufacturer_id, data):
    """Create a formulation: version 1, or the next version if the product
    already has formulations."""
    return _save_version(manufacturer_id, data)


def save_new_version(manufacturer_id, formulation, data):
    """Save edits to ``formulation`` as the product's next version."""
    return _save_version(manufacturer_id, {**data, "product_id": formulation["product_id"]})


def set_status(manufacturer_id, formulation, status):
    """Activate (deactivating the product's other versions) or deactivate."""
    with transaction() as conn, conn.cursor() as cur:
        if status == STATUS_ACTIVE:
            cur.execute(
                "UPDATE formulations SET status = %s "
                "WHERE product_id = %s AND manufacturer_id = %s AND status = %s AND id <> %s",
                (STATUS_INACTIVE, formulation["product_id"], manufacturer_id,
                 STATUS_ACTIVE, formulation["id"]),
            )
        cur.execute(
            "UPDATE formulations SET status = %s WHERE id = %s AND manufacturer_id = %s",
            (status, formulation["id"], manufacturer_id),
        )


def stats(manufacturer_id, current_only=False):
    row = query_one(
        "SELECT COUNT(*) AS total, COALESCE(SUM(status = %s), 0) AS active, "
        "COUNT(DISTINCT product_id) AS products "
        "FROM formulations f WHERE manufacturer_id = %s"
        + (f" AND {CURRENT_SQL}" if current_only else ""),
        (STATUS_ACTIVE, manufacturer_id),
    )
    return {
        "total": int(row["total"]),
        "active": int(row["active"]),
        "inactive": int(row["total"]) - int(row["active"]),
        "products_covered": int(row["products"]),
    }


# --- Calculations ----------------------------------------------------------------
def base_totals(items):
    """Total material requirement of the reference batch, per kind of unit."""
    return totals_by_dimension((i["quantity"], i["unit"]) for i in items)


_SMALLER = {"kg": "g", "L": "ml"}


def per_base_unit(quantity, unit, batch_quantity, batch_unit):
    """An ingredient's amount for 1 L (or 1 kg / 1 pc) of product.

    ``quantity`` ``unit`` is the recipe amount for ``batch_quantity``
    ``batch_unit``. Example: 10 kg per 100 L -> (100, 'g', 'L'), i.e. 100 g per
    1 L. Amounts under 1 kg or 1 L are shown in g or ml so they stay readable.
    Returns (amount, unit, base unit of the product).
    """
    base = BASE_UNIT[dimension(batch_unit)]
    value = Decimal(quantity) * convert(1, base, batch_unit) / Decimal(batch_quantity)
    if unit in _SMALLER and value < 1:
        value, unit = convert(value, unit, _SMALLER[unit]), _SMALLER[unit]
    return round_quantity(value), unit, base


def add_per_unit(items, batch_quantity, batch_unit, quantity_key="quantity", unit_key="unit"):
    """Set ``per_unit_quantity``/``per_unit_unit``/``per_unit_base`` on each item."""
    for item in items:
        value, value_unit, base = per_base_unit(
            item[quantity_key], item[unit_key], batch_quantity, batch_unit)
        item["per_unit_quantity"], item["per_unit_unit"], item["per_unit_base"] = (
            value, value_unit, base)
    return items


def parse_requirement_request(source, formulation):
    """Read ``quantity`` and ``unit`` for a scaled calculation.

    Returns (quantity, unit, errors).
    """
    errors = {}
    quantity, problem = parse_number(
        source.get("quantity"), "Production quantity", places=QUANTITY_PLACES,
        maximum=MAX_QUANTITY, positive=True,
    )
    if problem:
        errors["quantity"] = problem
    unit = normalize_unit(source.get("unit") or formulation["batch_unit"])
    if unit is None:
        errors["unit"] = "Unit must be one of: kg, g, L, ml, pcs."
    elif not compatible(unit, formulation["batch_unit"]):
        errors["unit"] = (
            f"This formulation's batch is measured in {formulation['batch_unit']}; "
            f"{unit} is not a compatible unit."
        )
    return quantity, unit, errors


def scale(formulation, items, quantity, unit):
    """Ingredient requirements for producing ``quantity`` ``unit`` of the product.

    Example: 20 kg of binder per 100 L batch -> 40 kg for 200 L. Each line also
    shows the requirement in the material's stock unit next to the current
    stock, for information only; no stock is reserved or deducted.
    """
    factor = convert(quantity, unit, formulation["batch_unit"]) / Decimal(
        formulation["batch_quantity"]
    )
    lines = []
    for item in items:
        required = Decimal(item["quantity"]) * factor
        in_stock_unit = convert(required, item["unit"], item["material_unit"])
        available = Decimal(item["current_stock"])
        per_unit, per_unit_unit, base = per_base_unit(
            item["quantity"], item["unit"], formulation["batch_quantity"],
            formulation["batch_unit"])
        lines.append({
            "per_unit_quantity": per_unit,
            "per_unit_unit": per_unit_unit,
            "per_unit_base": base,
            "raw_material_id": item["raw_material_id"],
            "material_name": item["material_name"],
            "material_code": item["material_code"],
            "base_quantity": item["quantity"],
            "unit": item["unit"],
            "required_quantity": round_quantity(required),
            "required_in_stock_unit": round_quantity(in_stock_unit),
            "stock_unit": item["material_unit"],
            "available_stock": available,
            "sufficient": available >= round_quantity(in_stock_unit),
        })
    return {
        "requested_quantity": quantity,
        "requested_unit": unit,
        "batch_quantity": formulation["batch_quantity"],
        "batch_unit": formulation["batch_unit"],
        "scale_factor": factor.quantize(Decimal("0.000001")),
        "per_unit_base": BASE_UNIT[dimension(formulation["batch_unit"])],
        "lines": lines,
        "totals": totals_by_dimension(
            (line["required_quantity"], line["unit"]) for line in lines
        ),
    }


# --- Pages ----------------------------------------------------------------------------
def _get_or_404(formulation_id):
    formulation = get_formulation(owner_id(), formulation_id)
    if formulation is None:
        abort(404)
    return formulation


def _form_context(form, items, errors, formulation=None):
    mine = owner_id()
    return {
        "form": form,
        "items": items or [{"raw_material_id": "", "quantity": "", "unit": ""}],
        "errors": errors,
        "formulation": formulation,
        "unit_choices": UNIT_CHOICES,
        "unit_kinds": {code: kind for code, (kind, _, _) in UNITS.items()},
        "products": query_all(
            "SELECT id, product_name, product_code, unit, status, "
            "EXISTS (SELECT 1 FROM formulations f WHERE f.product_id = products.id) "
            "AS has_formulation FROM products WHERE manufacturer_id = %s ORDER BY product_name",
            (mine,),
        ),
        "materials": query_all(
            "SELECT id, material_name, material_code, unit FROM raw_materials "
            "WHERE manufacturer_id = %s AND status = %s AND bucket_litres IS NULL "
            "ORDER BY material_name",
            (mine, STATUS_ACTIVE),
        ),
    }


@formulations_bp.route("")
@role_required(ROLE_MANUFACTURER)
def index():
    mine = owner_id()
    q = search_text(request.args)
    status = status_filter(request.args)
    product_id = _as_int(request.args.get("product_id"))
    return render_template(
        "formulations/list.html",
        formulations=list_formulations(mine, product_id, q, status, current_only=True),
        products=query_all(
            "SELECT id, product_name, product_code FROM products "
            "WHERE manufacturer_id = %s ORDER BY product_name",
            (mine,),
        ),
        q=q,
        status=status,
        product_id=product_id,
        counts=stats(mine, current_only=True),
    )


@formulations_bp.route("/new", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def create():
    product_id = _as_int(request.args.get("product_id"))
    form = {"status": STATUS_ACTIVE, "product_id": product_id or "", "batch_quantity": "100"}
    items, errors = None, {}
    if request.method == "POST":
        form = request.form.to_dict()
        items = ingredient_rows_from_form(request.form)
        v = validate(request.form, items, owner_id())
        errors = v.errors
        if not errors:
            replaces = current_formulation(owner_id(), v.data["product_id"])
            new_id = create_formulation(owner_id(), v.data)
            flash(f"Formulation {v.data['formulation_name']} has been created"
                  + (f" and replaces {replaces['formulation_name']} as the recipe of "
                     f"{replaces['product_name']}." if replaces else "."), "success")
            return redirect(url_for("formulations.detail", formulation_id=new_id))
        flash("Please correct the highlighted fields and try again.", "danger")
    return (
        render_template("formulations/form.html", **_form_context(form, items, errors)),
        400 if errors else 200,
    )


@formulations_bp.route("/<int:formulation_id>")
@role_required(ROLE_MANUFACTURER)
def detail(formulation_id):
    from modules.production import requirements

    mine = owner_id()
    formulation = _get_or_404(formulation_id)
    items = add_per_unit(get_items(formulation_id), formulation["batch_quantity"],
                         formulation["batch_unit"])
    result, calc_errors = None, {}
    calc = {"quantity": request.args.get("quantity", ""), "unit": request.args.get("unit", "")}
    if calc["quantity"]:
        quantity, unit, calc_errors = parse_requirement_request(request.args, formulation)
        if not calc_errors:
            # The same check production makes before a batch starts: free stock only.
            result = requirements(mine, formulation, quantity, unit)
    return render_template(
        "formulations/detail.html",
        formulation=formulation,
        items=items,
        totals=base_totals(items),
        current=None if formulation["is_current"]
        else current_formulation(mine, formulation["product_id"]),
        calc=calc,
        calc_errors=calc_errors,
        result=result,
        unit_choices=[
            (code, label) for code, label in UNIT_CHOICES
            if compatible(code, formulation["batch_unit"])
        ],
    ), (400 if calc_errors else 200)


@formulations_bp.route("/<int:formulation_id>/edit", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def edit(formulation_id):
    formulation = _get_or_404(formulation_id)
    form = {
        "formulation_name": formulation["formulation_name"],
        "batch_quantity": f"{formulation['batch_quantity'].normalize():f}",
        "batch_unit": formulation["batch_unit"],
        "status": STATUS_ACTIVE,
    }
    items = [
        {"raw_material_id": i["raw_material_id"],
         "quantity": f"{i['quantity'].normalize():f}", "unit": i["unit"]}
        for i in get_items(formulation_id)
    ]
    errors = {}
    if request.method == "POST":
        form = request.form.to_dict()
        items = ingredient_rows_from_form(request.form)
        product = {
            "id": formulation["product_id"],
            "product_name": formulation["product_name"],
            "unit": formulation["product_unit"],
        }
        v = validate(request.form, items, owner_id(), product=product)
        errors = v.errors
        if not errors:
            new_id = save_new_version(owner_id(), formulation, v.data)
            flash(f"Formulation {v.data['formulation_name']} has been updated. Batches "
                  "already produced keep the recipe they were made with.", "success")
            return redirect(url_for("formulations.detail", formulation_id=new_id))
        flash("Please correct the highlighted fields and try again.", "danger")
    return (
        render_template(
            "formulations/form.html", **_form_context(form, items, errors, formulation)
        ),
        400 if errors else 200,
    )


@formulations_bp.route("/<int:formulation_id>/status", methods=["POST"])
@role_required(ROLE_MANUFACTURER)
def change_status(formulation_id):
    formulation = _get_or_404(formulation_id)
    new_status = (request.form.get("status") or "").upper()
    if new_status not in RECORD_STATUSES:
        abort(400)
    set_status(owner_id(), formulation, new_status)
    if new_status == STATUS_ACTIVE:
        flash(f"{formulation['formulation_name']} is now the active formulation of "
              f"{formulation['product_name']}.", "success")
    else:
        flash(f"{formulation['formulation_name']} has been deactivated. It cannot be used "
              "for new production until it is activated again.", "success")
    return redirect(url_for("formulations.detail", formulation_id=formulation_id))

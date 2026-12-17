"""Phase 3 - Raw Material Management.

A material's opening stock is entered when it is added. After that, stock
changes only through a recorded purchase, a stock adjustment with a reason
(Inventory) or production, and each change is written to the stock movement
history (``inventory_transactions``). The web edit form therefore never
writes stock; the REST API may still correct the stock figure, which is
recorded as "stock figure edited".
A material is "low stock" when it is active, has a minimum stock level above
zero, and its current stock is at or below that level.
"""
import pymysql
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from database.db import execute, query_all, query_one, transaction
from modules.catalog_common import (
    RECORD_STATUSES,
    STATUS_ACTIVE,
    UNIT_CHOICES,
    CatalogError,
    Validator,
    compatible,
    is_duplicate_key,
    like_pattern,
    owner_id,
    search_text,
    status_filter,
)
from modules.role_management import ROLE_MANUFACTURER, role_required

raw_materials_bp = Blueprint(
    "raw_materials", __name__, url_prefix="/manufacturer/raw-materials"
)

SUGGESTED_CATEGORIES = (
    "Pigment", "Binder", "Extender", "Solvent", "Additive", "Preservative",
)

COLUMNS = (
    "m.id, m.manufacturer_id, m.material_code, m.material_name, m.category, "
    "m.description, m.unit, m.opening_stock, m.current_stock, m.minimum_stock, "
    "m.unit_price, m.supplier_name, m.supplier_contact, m.storage_location, "
    "m.status, m.created_at, m.updated_at"
)
# SQL condition (on alias m) for a material that needs restocking.
LOW_STOCK_SQL = (
    "(m.status = 'ACTIVE' AND m.minimum_stock > 0 AND m.current_stock <= m.minimum_stock)"
)


def is_low_stock(material):
    return (
        material["status"] == STATUS_ACTIVE
        and material["minimum_stock"] > 0
        and material["current_stock"] <= material["minimum_stock"]
    )


# --- Validation ------------------------------------------------------------------
def validate(source, creating):
    v = Validator(source)
    v.text("material_name", "Material name", 150)
    v.code("material_code", "Material code")
    v.text("category", "Material category", 80)
    v.text("description", "Description", 1000, required=False)
    v.unit("unit")
    opening = v.quantity("opening_stock", "Opening stock")
    # On creation the available stock starts at the opening stock unless given.
    v.quantity(
        "current_stock", "Current available stock",
        required=not creating, default=opening,
    )
    v.quantity("minimum_stock", "Minimum stock level", required=False, default=0)
    v.price("unit_price", "Unit purchase price")
    v.text("supplier_name", "Supplier name", 150)
    v.text("supplier_contact", "Supplier contact", 150, required=False)
    v.text("storage_location", "Storage location", 120, required=False)
    v.status()
    return v


# --- Data access -------------------------------------------------------------------
def list_materials(manufacturer_id, q="", category="", status="", low_only=False):
    sql = (
        f"SELECT {COLUMNS}, {LOW_STOCK_SQL} AS low_stock, "
        "(SELECT COUNT(*) FROM formulation_items i WHERE i.raw_material_id = m.id) AS usage_count "
        "FROM raw_materials m WHERE m.manufacturer_id = %s"
    )
    params = [manufacturer_id]
    if q:
        sql += (
            " AND (m.material_name LIKE %s OR m.material_code LIKE %s "
            "OR m.supplier_name LIKE %s)"
        )
        params.extend([like_pattern(q)] * 3)
    if category:
        sql += " AND m.category = %s"
        params.append(category)
    if status:
        sql += " AND m.status = %s"
        params.append(status)
    if low_only:
        sql += f" AND {LOW_STOCK_SQL}"
    sql += " ORDER BY m.material_name, m.id"
    return query_all(sql, params)


def get_material(manufacturer_id, material_id):
    return query_one(
        f"SELECT {COLUMNS}, {LOW_STOCK_SQL} AS low_stock FROM raw_materials m "
        "WHERE m.id = %s AND m.manufacturer_id = %s",
        (material_id, manufacturer_id),
    )


def categories(manufacturer_id):
    rows = query_all(
        "SELECT DISTINCT category FROM raw_materials WHERE manufacturer_id = %s ORDER BY category",
        (manufacturer_id,),
    )
    return [r["category"] for r in rows]


def low_stock(manufacturer_id, limit=None):
    sql = (
        f"SELECT {COLUMNS} FROM raw_materials m WHERE m.manufacturer_id = %s "
        f"AND {LOW_STOCK_SQL} ORDER BY (m.current_stock / m.minimum_stock), m.material_name"
    )
    params = [manufacturer_id]
    if limit:
        sql += " LIMIT %s"
        params.append(limit)
    return query_all(sql, params)


_WRITE_FIELDS = (
    "material_code", "material_name", "category", "description", "unit",
    "opening_stock", "current_stock", "minimum_stock", "unit_price",
    "supplier_name", "supplier_contact", "storage_location", "status",
)


def _duplicate(code):
    return CatalogError(
        f"You already have a raw material with the code {code}.", field="material_code"
    )


def _in_use_count(manufacturer_id, material_id):
    return query_one(
        "SELECT COUNT(DISTINCT formulation_id) AS n FROM formulation_items "
        "WHERE raw_material_id = %s AND manufacturer_id = %s",
        (material_id, manufacturer_id),
    )["n"]


def create_material(manufacturer_id, data):
    from modules.inventory import RAW_MATERIAL, record_movement

    try:
        with transaction():
            _, new_id = execute(
                "INSERT INTO raw_materials (manufacturer_id, " + ", ".join(_WRITE_FIELDS) + ") "
                "VALUES (%s" + ", %s" * len(_WRITE_FIELDS) + ")",
                (manufacturer_id, *[data[f] for f in _WRITE_FIELDS]),
            )
            if data["current_stock"]:
                record_movement(
                    manufacturer_id, manufacturer_id, RAW_MATERIAL, "OPENING",
                    data["current_stock"], data["current_stock"], data["unit"],
                    raw_material_id=new_id, reason="Stock entered when the material was added",
                )
    except pymysql.err.IntegrityError as exc:
        if is_duplicate_key(exc):
            raise _duplicate(data["material_code"]) from exc
        raise
    return new_id


def update_material(manufacturer_id, material_id, data, current, keep_stock=False):
    """Save a material's details. With ``keep_stock`` the stock figures are left
    exactly as they are in the database (production may have changed them since
    the form was opened)."""
    # Formulation ingredients are measured in this unit's dimension; changing
    # e.g. kg to L would make existing recipes meaningless.
    if not compatible(data["unit"], current["unit"]) and _in_use_count(
        manufacturer_id, material_id
    ):
        raise CatalogError(
            "The unit cannot be changed to a different kind of measure because "
            "formulations already use this material.",
            field="unit",
        )
    from modules.inventory import RAW_MATERIAL, record_movement

    try:
        with transaction():
            # Lock the row so the stock difference is measured against the
            # latest figure (production may have changed it meanwhile).
            before = query_one(
                "SELECT current_stock FROM raw_materials WHERE id = %s AND manufacturer_id = %s "
                "FOR UPDATE", (material_id, manufacturer_id),
            )
            fields = [f for f in _WRITE_FIELDS
                      if not (keep_stock and f in ("opening_stock", "current_stock"))]
            execute(
                "UPDATE raw_materials SET " + ", ".join(f"{f} = %s" for f in fields)
                + " WHERE id = %s AND manufacturer_id = %s",
                (*[data[f] for f in fields], material_id, manufacturer_id),
            )
            change = 0 if keep_stock else data["current_stock"] - before["current_stock"]
            if change:
                record_movement(
                    manufacturer_id, manufacturer_id, RAW_MATERIAL, "STOCK_EDIT", change,
                    data["current_stock"], data["unit"], raw_material_id=material_id,
                    reason="Stock figure edited on the raw material form",
                )
    except pymysql.err.IntegrityError as exc:
        if is_duplicate_key(exc):
            raise _duplicate(data["material_code"]) from exc
        raise


def set_status(manufacturer_id, material_id, status):
    execute(
        "UPDATE raw_materials SET status = %s WHERE id = %s AND manufacturer_id = %s",
        (status, material_id, manufacturer_id),
    )


def delete_material(manufacturer_id, material_id):
    used = _in_use_count(manufacturer_id, material_id)
    if used:
        raise CatalogError(
            f"This raw material cannot be deleted because {used} formulation "
            f"version{'s use' if used != 1 else ' uses'} it. Deactivate it instead."
        )
    try:
        execute(
            "DELETE FROM raw_materials WHERE id = %s AND manufacturer_id = %s",
            (material_id, manufacturer_id),
        )
    except pymysql.err.IntegrityError as exc:
        raise CatalogError(
            "This raw material is referenced by other records and cannot be deleted."
        ) from exc


def stats(manufacturer_id):
    row = query_one(
        "SELECT COUNT(*) AS total, COALESCE(SUM(m.status = 'ACTIVE'), 0) AS active, "
        f"COALESCE(SUM({LOW_STOCK_SQL}), 0) AS low_stock "
        "FROM raw_materials m WHERE m.manufacturer_id = %s",
        (manufacturer_id,),
    )
    total, active = int(row["total"]), int(row["active"])
    return {
        "total": total, "active": active, "inactive": total - active,
        "low_stock": int(row["low_stock"]),
    }


# --- Pages ----------------------------------------------------------------------------
def _get_or_404(material_id):
    material = get_material(owner_id(), material_id)
    if material is None:
        abort(404)
    return material


def _form_context(form, errors):
    return {
        "form": form,
        "errors": errors,
        "unit_choices": UNIT_CHOICES,
        "category_suggestions": sorted(
            set(SUGGESTED_CATEGORIES) | set(categories(owner_id()))
        ),
    }


@raw_materials_bp.route("")
@role_required(ROLE_MANUFACTURER)
def index():
    mine = owner_id()
    q = search_text(request.args)
    status = status_filter(request.args)
    low_only = request.args.get("stock") == "low"
    all_categories = categories(mine)
    category = request.args.get("category", "").strip()
    if category not in all_categories:
        category = ""
    return render_template(
        "raw_materials/list.html",
        materials=list_materials(mine, q, category, status, low_only),
        q=q,
        category=category,
        status=status,
        low_only=low_only,
        categories=all_categories,
        counts=stats(mine),
    )


@raw_materials_bp.route("/new", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def create():
    form, errors = {"status": STATUS_ACTIVE, "unit": "kg", "minimum_stock": "0"}, {}
    if request.method == "POST":
        form = request.form.to_dict()
        v = validate(request.form, creating=True)
        errors = v.errors
        if not errors:
            try:
                new_id = create_material(owner_id(), v.data)
            except CatalogError as exc:
                errors = {exc.field: exc.message}
            else:
                flash(f"Raw material {v.data['material_name']} has been added.", "success")
                return redirect(url_for("raw_materials.detail", material_id=new_id))
        flash("Please correct the highlighted fields and try again.", "danger")
    return (
        render_template("raw_materials/form.html", material=None, **_form_context(form, errors)),
        400 if errors else 200,
    )


@raw_materials_bp.route("/<int:material_id>")
@role_required(ROLE_MANUFACTURER)
def detail(material_id):
    from modules.formulations import formulations_using_material

    from modules.inventory import movements

    material = _get_or_404(material_id)
    history, _ = movements(owner_id(), raw_material_id=material_id, limit=5)
    return render_template(
        "raw_materials/detail.html",
        material=material,
        used_in=formulations_using_material(owner_id(), material_id),
        history=history,
    )


@raw_materials_bp.route("/<int:material_id>/edit", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def edit(material_id):
    material = _get_or_404(material_id)
    form = {
        **material,
        **{k: f"{material[k]:f}" for k in
           ("opening_stock", "current_stock", "minimum_stock", "unit_price")},
    }
    errors = {}
    if request.method == "POST":
        form = request.form.to_dict()
        # Stock is not on the edit form: it changes through purchases,
        # adjustments and production, so the stored figures are kept.
        source = {**form, **{k: f"{material[k]:f}" for k in ("opening_stock", "current_stock")}}
        v = validate(source, creating=False)
        errors = v.errors
        if not errors:
            try:
                update_material(owner_id(), material_id, v.data, material, keep_stock=True)
            except CatalogError as exc:
                errors = {exc.field: exc.message}
            else:
                flash(f"Raw material {v.data['material_name']} has been updated.", "success")
                return redirect(url_for("raw_materials.detail", material_id=material_id))
        flash("Please correct the highlighted fields and try again.", "danger")
    return (
        render_template("raw_materials/form.html", material=material, **_form_context(form, errors)),
        400 if errors else 200,
    )


@raw_materials_bp.route("/<int:material_id>/status", methods=["POST"])
@role_required(ROLE_MANUFACTURER)
def change_status(material_id):
    material = _get_or_404(material_id)
    new_status = (request.form.get("status") or "").upper()
    if new_status not in RECORD_STATUSES:
        abort(400)
    set_status(owner_id(), material_id, new_status)
    word = "activated" if new_status == STATUS_ACTIVE else "deactivated"
    flash(f"Raw material {material['material_name']} has been {word}.", "success")
    if request.form.get("next") == "list":
        return redirect(url_for("raw_materials.index"))
    return redirect(url_for("raw_materials.detail", material_id=material_id))


@raw_materials_bp.route("/<int:material_id>/delete", methods=["POST"])
@role_required(ROLE_MANUFACTURER)
def delete(material_id):
    material = _get_or_404(material_id)
    try:
        delete_material(owner_id(), material_id)
    except CatalogError as exc:
        flash(exc.message, "warning")
        return redirect(url_for("raw_materials.detail", material_id=material_id))
    flash(f"Raw material {material['material_name']} has been deleted.", "success")
    return redirect(url_for("raw_materials.index"))

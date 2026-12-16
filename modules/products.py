"""Phase 3 - Product Management: the manufacturer's paint catalogue.

Every query is limited to the signed-in manufacturer's own records
(``manufacturer_id``); another manufacturer's product answers 404.
"""
import re

import pymysql
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from database.db import execute, query_all, query_one
from modules.catalog_common import (
    keep,
    product_filters,
    MAX_QUANTITY,
    QUANTITY_PLACES,
    RECORD_STATUSES,
    STATUS_ACTIVE,
    UNIT_CHOICES,
    CatalogError,
    Validator,
    compatible,
    fmt_quantity,
    is_duplicate_key,
    like_pattern,
    normalize_unit,
    owner_id,
    parse_number,
    search_text,
    status_filter,
)
from modules.role_management import ROLE_MANUFACTURER, role_required

products_bp = Blueprint("products", __name__, url_prefix="/manufacturer/products")

# Suggestions offered in the form; manufacturers may type any other value.
SUGGESTED_CATEGORIES = (
    "Interior Emulsion", "Exterior Emulsion", "Acrylic Distemper",
    "Enamel Paint", "Primer", "Waterproof Paint",
)
SUGGESTED_PAINT_TYPES = (
    "Water-based", "Solvent-based", "Oil-based", "Acrylic", "Alkyd", "Epoxy",
)
MAX_PACK_SIZES = 20
_PACK_SIZE = re.compile(r"^(\d+(?:\.\d+)?)\s*([A-Za-z]+)$")

COLUMNS = (
    "p.id, p.manufacturer_id, p.product_code, p.product_name, p.category, "
    "p.paint_type, p.description, p.packaging_sizes, p.unit, p.base_price, "
    "p.status, p.created_at, p.updated_at"
)


# --- Validation ------------------------------------------------------------------
def parse_packaging(value, product_unit):
    """'1 L, 4L, 10 L' -> ('1 L, 4 L, 10 L', None) or (None, error message).

    Every size needs a quantity and a unit of the same kind as the product's
    unit (a product sold in litres cannot come in kilogram packs).
    """
    if isinstance(value, (list, tuple)):
        parts = [str(p).strip() for p in value]
    else:
        parts = [p.strip() for p in str(value or "").split(",")]
    parts = [p for p in parts if p]
    if not parts:
        return None, "Enter at least one packaging size, for example 1 L, 4 L, 20 L."
    if len(parts) > MAX_PACK_SIZES:
        return None, f"Enter at most {MAX_PACK_SIZES} packaging sizes."

    sizes = []
    for part in parts:
        match = _PACK_SIZE.match(part)
        unit = normalize_unit(match.group(2)) if match else None
        if unit is None:
            return None, f"'{part}' is not a valid size. Use a number and a unit, such as 4 L or 500 ml."
        amount, problem = parse_number(
            match.group(1), "Packaging size", places=QUANTITY_PLACES,
            maximum=MAX_QUANTITY, positive=True,
        )
        if problem:
            return None, f"'{part}': {problem}"
        if product_unit and not compatible(unit, product_unit):
            return None, f"'{part}' does not match the product's unit ({product_unit})."
        size = f"{fmt_quantity(amount)} {unit}"
        if size not in sizes:
            sizes.append(size)

    text = ", ".join(sizes)
    if len(text) > 255:
        return None, "The packaging sizes list is too long."
    return text, None


def validate(source):
    v = Validator(source)
    v.text("product_name", "Product name", 150)
    v.code("product_code", "Product code")
    v.text("category", "Product category", 80)
    v.text("paint_type", "Paint type", 80)
    v.text("description", "Description", 1000, required=False)
    unit = v.unit("unit")
    v.price("base_price", "Base selling price")
    v.status()
    sizes, problem = parse_packaging(source.get("packaging_sizes"), unit)
    if problem:
        v.error("packaging_sizes", problem)
    v.data["packaging_sizes"] = sizes
    return v


# --- Data access -------------------------------------------------------------------
def list_products(manufacturer_id, q="", category="", status=""):
    sql = f"SELECT {COLUMNS}, " \
          "(SELECT COUNT(*) FROM formulations f WHERE f.product_id = p.id) AS formulation_count, " \
          "(SELECT COALESCE(SUM(g.quantity_available), 0) FROM finished_goods_inventory g " \
          "WHERE g.product_id = p.id) AS free_packs " \
          "FROM products p WHERE p.manufacturer_id = %s"
    params = [manufacturer_id]
    if q:
        sql += " AND (p.product_name LIKE %s OR p.product_code LIKE %s OR p.paint_type LIKE %s)"
        params.extend([like_pattern(q)] * 3)
    if category:
        sql += " AND p.category = %s"
        params.append(category)
    if status:
        sql += " AND p.status = %s"
        params.append(status)
    sql += " ORDER BY p.product_name, p.id"
    return query_all(sql, params)


def get_product(manufacturer_id, product_id):
    return query_one(
        f"SELECT {COLUMNS} FROM products p WHERE p.id = %s AND p.manufacturer_id = %s",
        (product_id, manufacturer_id),
    )


def categories(manufacturer_id):
    rows = query_all(
        "SELECT DISTINCT category FROM products WHERE manufacturer_id = %s ORDER BY category",
        (manufacturer_id,),
    )
    return [r["category"] for r in rows]


def paint_types(manufacturer_id):
    rows = query_all(
        "SELECT DISTINCT paint_type FROM products WHERE manufacturer_id = %s ORDER BY paint_type",
        (manufacturer_id,),
    )
    return [r["paint_type"] for r in rows]


_WRITE_FIELDS = (
    "product_code", "product_name", "category", "paint_type", "description",
    "packaging_sizes", "unit", "base_price", "status",
)


def _duplicate(code):
    return CatalogError(
        f"You already have a product with the code {code}.", field="product_code"
    )


def create_product(manufacturer_id, data):
    try:
        _, new_id = execute(
            "INSERT INTO products (manufacturer_id, " + ", ".join(_WRITE_FIELDS) + ") "
            "VALUES (%s" + ", %s" * len(_WRITE_FIELDS) + ")",
            (manufacturer_id, *[data[f] for f in _WRITE_FIELDS]),
        )
    except pymysql.err.IntegrityError as exc:
        if is_duplicate_key(exc):
            raise _duplicate(data["product_code"]) from exc
        raise
    return new_id


def update_product(manufacturer_id, product_id, data):
    try:
        execute(
            "UPDATE products SET " + ", ".join(f"{f} = %s" for f in _WRITE_FIELDS)
            + " WHERE id = %s AND manufacturer_id = %s",
            (*[data[f] for f in _WRITE_FIELDS], product_id, manufacturer_id),
        )
    except pymysql.err.IntegrityError as exc:
        if is_duplicate_key(exc):
            raise _duplicate(data["product_code"]) from exc
        raise


def set_status(manufacturer_id, product_id, status):
    execute(
        "UPDATE products SET status = %s WHERE id = %s AND manufacturer_id = %s",
        (status, product_id, manufacturer_id),
    )


def delete_product(manufacturer_id, product_id):
    """Delete a product that nothing depends on yet."""
    used = query_one(
        "SELECT COUNT(*) AS n FROM formulations WHERE product_id = %s AND manufacturer_id = %s",
        (product_id, manufacturer_id),
    )["n"]
    if used:
        raise CatalogError(
            f"This product cannot be deleted because it has {used} "
            f"formulation version{'s' if used != 1 else ''}. Deactivate it instead."
        )
    try:
        execute(
            "DELETE FROM products WHERE id = %s AND manufacturer_id = %s",
            (product_id, manufacturer_id),
        )
    except pymysql.err.IntegrityError as exc:  # a dependent row appeared meanwhile
        raise CatalogError(
            "This product is referenced by other records and cannot be deleted."
        ) from exc


def stats(manufacturer_id):
    row = query_one(
        "SELECT COUNT(*) AS total, COALESCE(SUM(status = %s), 0) AS active "
        "FROM products WHERE manufacturer_id = %s",
        (STATUS_ACTIVE, manufacturer_id),
    )
    total, active = int(row["total"]), int(row["active"])
    return {"total": total, "active": active, "inactive": total - active}


# --- Pages ----------------------------------------------------------------------------
def _get_or_404(product_id):
    product = get_product(owner_id(), product_id)
    if product is None:
        abort(404)
    return product


def _form_context(form, errors):
    mine = owner_id()
    return {
        "form": form,
        "errors": errors,
        "unit_choices": UNIT_CHOICES,
        "category_suggestions": sorted(set(SUGGESTED_CATEGORIES) | set(categories(mine))),
        "paint_type_suggestions": sorted(set(SUGGESTED_PAINT_TYPES) | set(paint_types(mine))),
    }


@products_bp.route("")
@role_required(ROLE_MANUFACTURER)
def index():
    mine = owner_id()
    q = search_text(request.args)
    status = status_filter(request.args)
    filters = product_filters(request.args)
    all_categories = categories(mine)
    category = request.args.get("category", "").strip()
    if category not in all_categories:
        category = ""
    return render_template(
        "products/list.html",
        products=keep(list_products(mine, q, category, status), filters,
                      free_key="free_packs", price_key="base_price"),
        filters=filters,
        q=q,
        category=category,
        status=status,
        categories=all_categories,
        counts=stats(mine),
    )


@products_bp.route("/new", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def create():
    form, errors = {"status": STATUS_ACTIVE, "unit": "L"}, {}
    if request.method == "POST":
        form = request.form.to_dict()
        v = validate(request.form)
        errors = v.errors
        if not errors:
            try:
                new_id = create_product(owner_id(), v.data)
            except CatalogError as exc:
                errors = {exc.field: exc.message}
            else:
                flash(f"Product {v.data['product_name']} has been added.", "success")
                return redirect(url_for("products.detail", product_id=new_id))
        flash("Please correct the highlighted fields and try again.", "danger")
    return (
        render_template("products/form.html", product=None, **_form_context(form, errors)),
        400 if errors else 200,
    )


@products_bp.route("/<int:product_id>")
@role_required(ROLE_MANUFACTURER)
def detail(product_id):
    from modules.formulations import list_formulations

    product = _get_or_404(product_id)
    current = list_formulations(owner_id(), product_id=product_id, current_only=True)
    return render_template(
        "products/detail.html",
        product=product,
        formulation=current[0] if current else None,
    )


@products_bp.route("/<int:product_id>/edit", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def edit(product_id):
    product = _get_or_404(product_id)
    form = {**product, "base_price": f"{product['base_price']:f}"}
    errors = {}
    if request.method == "POST":
        form = request.form.to_dict()
        v = validate(request.form)
        errors = v.errors
        if not errors:
            try:
                update_product(owner_id(), product_id, v.data)
            except CatalogError as exc:
                errors = {exc.field: exc.message}
            else:
                flash(f"Product {v.data['product_name']} has been updated.", "success")
                return redirect(url_for("products.detail", product_id=product_id))
        flash("Please correct the highlighted fields and try again.", "danger")
    return (
        render_template("products/form.html", product=product, **_form_context(form, errors)),
        400 if errors else 200,
    )


@products_bp.route("/<int:product_id>/status", methods=["POST"])
@role_required(ROLE_MANUFACTURER)
def change_status(product_id):
    product = _get_or_404(product_id)
    new_status = (request.form.get("status") or "").upper()
    if new_status not in RECORD_STATUSES:
        abort(400)
    set_status(owner_id(), product_id, new_status)
    word = "activated" if new_status == STATUS_ACTIVE else "deactivated"
    flash(f"Product {product['product_name']} has been {word}.", "success")
    if request.form.get("next") == "list":
        return redirect(url_for("products.index"))
    return redirect(url_for("products.detail", product_id=product_id))


@products_bp.route("/<int:product_id>/delete", methods=["POST"])
@role_required(ROLE_MANUFACTURER)
def delete(product_id):
    product = _get_or_404(product_id)
    try:
        delete_product(owner_id(), product_id)
    except CatalogError as exc:
        flash(exc.message, "warning")
        return redirect(url_for("products.detail", product_id=product_id))
    flash(f"Product {product['product_name']} has been deleted.", "success")
    return redirect(url_for("products.index"))


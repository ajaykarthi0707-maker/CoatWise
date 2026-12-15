"""Phase 3 REST API for products, raw materials, formulations and the
manufacturer dashboard statistics (extended with Phase 4 figures; the Phase 4
production, inventory and cost endpoints live in modules/production_api.py).

Authentication is the normal CoatWise sign-in session. Requests that change
data (POST, PUT, PATCH, DELETE) must send the CSRF token in an ``X-CSRFToken``
header; ``GET /api/csrf-token`` returns it.

Access:
  * Manufacturers read and change only their own records.
  * Admin may read (never change) any manufacturer's records. List and
    statistics endpoints then need ``?manufacturer_id=``.
  * Distributors and dealers get 403.

Every response has the same shape:
  success: {"success": true,  "data": ...}
  failure: {"success": false, "error": {"message": "...", "fields": {...}}}
"""
from functools import wraps

import pymysql
from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user
from flask_wtf.csrf import generate_csrf

from database.db import query_one
from modules import formulations, products, raw_materials
from modules.catalog_common import (
    RECORD_STATUSES,
    CatalogError,
    jsonable,
    search_text,
    status_filter,
)
from modules.role_management import ROLE_ADMIN, ROLE_MANUFACTURER

api_bp = Blueprint("api", __name__, url_prefix="/api")


# --- Responses ---------------------------------------------------------------------
def ok(data, status=200):
    return jsonify({"success": True, "data": data}), status


def fail(message, status, fields=None):
    error = {"message": message}
    if fields:
        error["fields"] = fields
    return jsonify({"success": False, "error": error}), status


def _invalid(errors):
    return fail("Validation failed.", 400, errors)


def api_access(*roles):
    """Allow signed-in users with one of ``roles``; answer JSON otherwise.

    Database failures are logged and reported as a generic 500 so that no
    SQL or connection details reach the client.
    """

    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not current_user.is_authenticated:
                return fail("Authentication required.", 401)
            if current_user.role not in roles:
                return fail("You do not have permission to use this resource.", 403)
            try:
                return view(*args, **kwargs)
            except CatalogError as exc:
                fields = {exc.field: exc.message} if exc.field else None
                return fail(exc.message, exc.http_status, fields)
            except pymysql.MySQLError:
                current_app.logger.exception("Database error in %s", request.path)
                return fail("A database error occurred. Please try again.", 500)

        return wrapped

    return decorator


READ = (ROLE_MANUFACTURER, ROLE_ADMIN)
WRITE = (ROLE_MANUFACTURER,)


def _json_body():
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else None


def _list_scope():
    """Manufacturer whose records a list/statistics request reads.

    Returns (manufacturer_id, error_response).
    """
    if current_user.role == ROLE_MANUFACTURER:
        return current_user.id, None
    raw = request.args.get("manufacturer_id", "")
    if not raw.isdigit():
        return None, fail("manufacturer_id is required for Admin requests.", 400)
    row = query_one(
        "SELECT id FROM users WHERE id = %s AND role = %s", (int(raw), ROLE_MANUFACTURER)
    )
    if row is None:
        return None, fail("Manufacturer not found.", 404)
    return row["id"], None


def _record_scope(table, record_id):
    """Manufacturer whose record ``record_id`` is read: one's own, or, for
    Admin, the record's owner. None when the record is not visible."""
    if current_user.role == ROLE_MANUFACTURER:
        return current_user.id
    row = query_one(f"SELECT manufacturer_id FROM {table} WHERE id = %s", (record_id,))
    return row["manufacturer_id"] if row else None


# --- Serializers --------------------------------------------------------------------
def product_json(row):
    data = jsonable(row)
    data["packaging_sizes"] = [s for s in row["packaging_sizes"].split(", ") if s]
    return data


def material_json(row):
    data = jsonable(row)
    data["low_stock"] = raw_materials.is_low_stock(row)
    return data


def _totals_json(totals):
    return [{"unit": unit, "quantity": float(qty)} for unit, qty in totals]


def formulation_json(row, with_items=True):
    data = jsonable(row)
    if with_items:
        items = formulations.get_items(row["id"])
        data["items"] = [jsonable(i) for i in items]
        data["total_requirement"] = _totals_json(formulations.base_totals(items))
    return data


# --- Session helper -------------------------------------------------------------------
@api_bp.route("/csrf-token")
@api_access(ROLE_MANUFACTURER, ROLE_ADMIN)
def csrf_token():
    return ok({"csrf_token": generate_csrf()})


# --- Products --------------------------------------------------------------------------
@api_bp.route("/products", methods=["GET"])
@api_access(*READ)
def list_products():
    scope, error = _list_scope()
    if error:
        return error
    rows = products.list_products(
        scope, search_text(request.args), request.args.get("category", "").strip(),
        status_filter(request.args),
    )
    return ok([product_json(r) for r in rows])


@api_bp.route("/products", methods=["POST"])
@api_access(*WRITE)
def create_product():
    body = _json_body()
    if body is None:
        return fail("Request body must be a JSON object.", 400)
    v = products.validate(body)
    if v.errors:
        return _invalid(v.errors)
    new_id = products.create_product(current_user.id, v.data)
    return ok(product_json(products.get_product(current_user.id, new_id)), 201)


@api_bp.route("/products/<int:product_id>", methods=["GET"])
@api_access(*READ)
def get_product(product_id):
    scope = _record_scope("products", product_id)
    row = scope and products.get_product(scope, product_id)
    if not row:
        return fail("Product not found.", 404)
    data = product_json(row)
    data["formulations"] = [
        formulation_json(f, with_items=False)
        for f in formulations.list_formulations(scope, product_id=product_id)
    ]
    return ok(data)


@api_bp.route("/products/<int:product_id>", methods=["PUT"])
@api_access(*WRITE)
def update_product(product_id):
    if products.get_product(current_user.id, product_id) is None:
        return fail("Product not found.", 404)
    body = _json_body()
    if body is None:
        return fail("Request body must be a JSON object.", 400)
    v = products.validate(body)
    if v.errors:
        return _invalid(v.errors)
    products.update_product(current_user.id, product_id, v.data)
    return ok(product_json(products.get_product(current_user.id, product_id)))


@api_bp.route("/products/<int:product_id>", methods=["DELETE"])
@api_access(*WRITE)
def delete_product(product_id):
    if products.get_product(current_user.id, product_id) is None:
        return fail("Product not found.", 404)
    products.delete_product(current_user.id, product_id)
    return ok({"id": product_id, "deleted": True})


# --- Raw materials -----------------------------------------------------------------------
@api_bp.route("/raw-materials", methods=["GET"])
@api_access(*READ)
def list_materials():
    scope, error = _list_scope()
    if error:
        return error
    rows = raw_materials.list_materials(
        scope, search_text(request.args), request.args.get("category", "").strip(),
        status_filter(request.args), request.args.get("stock") == "low",
    )
    return ok([material_json(r) for r in rows])


@api_bp.route("/raw-materials", methods=["POST"])
@api_access(*WRITE)
def create_material():
    body = _json_body()
    if body is None:
        return fail("Request body must be a JSON object.", 400)
    v = raw_materials.validate(body, creating=True)
    if v.errors:
        return _invalid(v.errors)
    new_id = raw_materials.create_material(current_user.id, v.data)
    return ok(material_json(raw_materials.get_material(current_user.id, new_id)), 201)


@api_bp.route("/raw-materials/<int:material_id>", methods=["GET"])
@api_access(*READ)
def get_material(material_id):
    scope = _record_scope("raw_materials", material_id)
    row = scope and raw_materials.get_material(scope, material_id)
    if not row:
        return fail("Raw material not found.", 404)
    return ok(material_json(row))


@api_bp.route("/raw-materials/<int:material_id>", methods=["PUT"])
@api_access(*WRITE)
def update_material(material_id):
    current = raw_materials.get_material(current_user.id, material_id)
    if current is None:
        return fail("Raw material not found.", 404)
    body = _json_body()
    if body is None:
        return fail("Request body must be a JSON object.", 400)
    v = raw_materials.validate(body, creating=False)
    if v.errors:
        return _invalid(v.errors)
    raw_materials.update_material(current_user.id, material_id, v.data, current)
    return ok(material_json(raw_materials.get_material(current_user.id, material_id)))


@api_bp.route("/raw-materials/<int:material_id>", methods=["DELETE"])
@api_access(*WRITE)
def delete_material(material_id):
    if raw_materials.get_material(current_user.id, material_id) is None:
        return fail("Raw material not found.", 404)
    raw_materials.delete_material(current_user.id, material_id)
    return ok({"id": material_id, "deleted": True})


# --- Formulations ---------------------------------------------------------------------------
@api_bp.route("/formulations", methods=["GET"])
@api_access(*READ)
def list_formulations():
    scope, error = _list_scope()
    if error:
        return error
    product_id = request.args.get("product_id", "")
    rows = formulations.list_formulations(
        scope, int(product_id) if product_id.isdigit() else None,
        search_text(request.args), status_filter(request.args),
    )
    return ok([formulation_json(r, with_items=False) for r in rows])


@api_bp.route("/formulations", methods=["POST"])
@api_access(*WRITE)
def create_formulation():
    body = _json_body()
    if body is None:
        return fail("Request body must be a JSON object.", 400)
    v = formulations.validate(body, body.get("items"), current_user.id)
    if v.errors:
        return _invalid(v.errors)
    new_id = formulations.create_formulation(current_user.id, v.data)
    return ok(formulation_json(formulations.get_formulation(current_user.id, new_id)), 201)


def _visible_formulation(formulation_id):
    scope = _record_scope("formulations", formulation_id)
    row = scope and formulations.get_formulation(scope, formulation_id)
    return (scope, row) if row else (None, None)


@api_bp.route("/formulations/<int:formulation_id>", methods=["GET"])
@api_access(*READ)
def get_formulation(formulation_id):
    _, row = _visible_formulation(formulation_id)
    if row is None:
        return fail("Formulation not found.", 404)
    return ok(formulation_json(row))


@api_bp.route("/formulations/<int:formulation_id>", methods=["PUT"])
@api_access(*WRITE)
def update_formulation(formulation_id):
    """Save the changes as the product's next version (the old one is kept)."""
    current = formulations.get_formulation(current_user.id, formulation_id)
    if current is None:
        return fail("Formulation not found.", 404)
    body = _json_body()
    if body is None:
        return fail("Request body must be a JSON object.", 400)
    product = {
        "id": current["product_id"],
        "product_name": current["product_name"],
        "unit": current["product_unit"],
    }
    v = formulations.validate(body, body.get("items"), current_user.id, product=product)
    if v.errors:
        return _invalid(v.errors)
    new_id = formulations.save_new_version(current_user.id, current, v.data)
    data = formulation_json(formulations.get_formulation(current_user.id, new_id))
    data["previous_version_id"] = formulation_id
    return ok(data, 201)


@api_bp.route("/formulations/<int:formulation_id>/status", methods=["PATCH"])
@api_access(*WRITE)
def formulation_status(formulation_id):
    current = formulations.get_formulation(current_user.id, formulation_id)
    if current is None:
        return fail("Formulation not found.", 404)
    body = _json_body() or {}
    status = str(body.get("status") or "").upper()
    if status not in RECORD_STATUSES:
        return _invalid({"status": "Status must be ACTIVE or INACTIVE."})
    formulations.set_status(current_user.id, current, status)
    return ok(formulation_json(formulations.get_formulation(current_user.id, formulation_id),
                               with_items=False))


@api_bp.route("/formulations/<int:formulation_id>/versions", methods=["GET"])
@api_access(*READ)
def formulation_versions(formulation_id):
    scope, row = _visible_formulation(formulation_id)
    if row is None:
        return fail("Formulation not found.", 404)
    return ok([jsonable(v) for v in formulations.versions(scope, row["product_id"])])


@api_bp.route("/formulations/<int:formulation_id>/requirements", methods=["GET"])
@api_access(*READ)
def formulation_requirements(formulation_id):
    """Ingredient quantities scaled to ``?quantity=&unit=`` (read only)."""
    _, row = _visible_formulation(formulation_id)
    if row is None:
        return fail("Formulation not found.", 404)
    quantity, unit, errors = formulations.parse_requirement_request(request.args, row)
    if errors:
        return _invalid(errors)
    result = formulations.scale(row, formulations.get_items(formulation_id), quantity, unit)
    result["lines"] = [jsonable(line) for line in result["lines"]]
    result["totals"] = _totals_json(result["totals"])
    return ok(jsonable(result))


# --- Dashboard ---------------------------------------------------------------------------------
def dashboard_stats(manufacturer_id):
    material_stats = raw_materials.stats(manufacturer_id)
    return {
        "products": products.stats(manufacturer_id),
        "formulations": formulations.stats(manufacturer_id),
        "raw_materials": {k: v for k, v in material_stats.items() if k != "low_stock"},
        "low_stock_materials": material_stats["low_stock"],
        **production_dashboard_stats(manufacturer_id),
    }


def production_dashboard_stats(manufacturer_id):
    """Phase 4 figures: batches, stock (per kind of unit) and production cost."""
    from modules import costs, inventory, production

    batch_stats = production.stats(manufacturer_id)
    stock = inventory.stats(manufacturer_id)

    def totals(pairs):
        return [{"unit": unit, "quantity": float(qty)} for unit, qty in pairs]

    return {
        "production": {
            "total_batches": batch_stats["total"],
            "completed_batches": batch_stats["completed"],
            "ongoing_batches": batch_stats["ongoing"],
            "by_status": batch_stats["by_status"],
        },
        "inventory": {
            "raw_material_stock": totals(stock["raw_material_stock"]),
            "finished_goods_packs": stock["finished_goods_packs"],
            "finished_goods_reserved": stock["finished_goods_reserved"],
            "finished_goods_stock": totals(stock["finished_goods_stock"]),
        },
        "costs": {
            "total_production_cost": float(costs.stats(manufacturer_id)["total_production_cost"]),
        },
    }


@api_bp.route("/dashboard/stats", methods=["GET"])
@api_access(*READ)
def stats():
    scope, error = _list_scope()
    if error:
        return error
    return ok(dashboard_stats(scope))


@api_bp.route("/dashboard/low-stock", methods=["GET"])
@api_access(*READ)
def low_stock():
    scope, error = _list_scope()
    if error:
        return error
    return ok([material_json(r) for r in raw_materials.low_stock(scope)])

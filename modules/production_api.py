"""Phase 4 REST API: production batches, inventory and production costs.

Same conventions as the Phase 3 API (modules/manufacturer_api.py): the normal
sign-in session, an ``X-CSRFToken`` header on writes, and the response shape
``{"success": true, "data": ...}`` / ``{"success": false, "error": {...}}``.

Access: manufacturers read and change only their own records; Admin may read
any manufacturer's records (list endpoints need ``?manufacturer_id=``);
distributors and dealers get 403; signed-out callers get 401. Another
manufacturer's batch answers 404, exactly like a batch that does not exist.
"""
from flask import Blueprint, request
from flask_login import current_user

from modules import costs, inventory, production
from modules.catalog_common import CatalogError, jsonable, search_text
from modules.formulations import get_formulation, parse_requirement_request
from modules.manufacturer_api import (
    READ,
    WRITE,
    _invalid,
    _json_body,
    _list_scope,
    _record_scope,
    api_access,
    fail,
    ok,
)

production_api_bp = Blueprint("production_api", __name__, url_prefix="/api")


def _int_arg(name):
    value = request.args.get(name, "")
    return int(value) if value.isdigit() and len(value) < 10 else None


def _body_or_400():
    body = _json_body()
    if body is None:
        raise CatalogError("Request body must be a JSON object.", http_status=400)
    return body


def _rows(rows):
    return [jsonable(r) for r in rows]


def _requirements_json(result):
    data = jsonable({k: v for k, v in result.items() if k not in ("lines", "totals")})
    data["lines"] = _rows(result["lines"])
    data["totals"] = [{"unit": u, "quantity": float(q)} for u, q in result["totals"]]
    return data


def _cost_json(sheet):
    data = {
        "batch_id": sheet["batch"]["id"],
        "batch_code": sheet["batch"]["batch_code"],
        "status": sheet["batch"]["status"],
        "estimate": sheet["estimate"],
        "raw_material_cost": float(sheet["raw_material_cost"]),
        "expenses": {k.lower(): float(v) for k, v in sheet["expenses"].items()},
        "total_cost": float(sheet["total_cost"]),
        "quantity": float(sheet["quantity"]),
        "unit": sheet["unit"],
        "cost_per_unit": float(sheet["cost_per_unit"]) if sheet["cost_per_unit"] is not None else None,
        "materials": _rows(sheet["lines"]),
        "expense_entries": _rows(sheet["expense_rows"]),
        "packs": _rows(sheet["packs"]),
    }
    return data


def _batch_json(scope, batch, full=True):
    data = jsonable(batch)
    if full:
        data["requirements"] = _rows(production.consumption_lines(batch["id"]))
        data["history"] = _rows(production.events(batch["id"]))
        data["finished_goods"] = _rows(inventory.finished_goods_lots(scope, batch_id=batch["id"]))
        data["cost"] = _cost_json(costs.breakdown(scope, batch["id"]))
    return data


def _batch_scope(batch_id):
    scope = _record_scope("production_batches", batch_id)
    batch = scope and production.get_batch(scope, batch_id)
    if not batch:
        raise CatalogError("Production batch not found.", http_status=404)
    return scope, batch


def _own_batch(batch_id):
    batch = production.get_batch(current_user.id, batch_id)
    if batch is None:
        raise CatalogError("Production batch not found.", http_status=404)
    return batch


def _consumption_values(items, batch_id):
    if not isinstance(items, list):
        raise CatalogError("items must be a list of {raw_material_id, actual_quantity}.",
                           field="items", http_status=400)
    entries = {}
    for item in items:
        material_id = item.get("raw_material_id") if isinstance(item, dict) else None
        if isinstance(material_id, bool) or not isinstance(material_id, int):
            raise CatalogError("Each item needs a numeric raw_material_id.", field="items",
                               http_status=400)
        entries[material_id] = item.get("actual_quantity")
    values, errors = production.parse_consumption(entries, production.consumption_lines(batch_id))
    missing = [k for k, v in entries.items() if v in (None, "")]
    for material_id in missing:
        errors[f"actual_{material_id}"] = "Actual quantity is required."
    return values, errors


# --- Production ------------------------------------------------------------------------
@production_api_bp.route("/production/batches", methods=["GET"])
@api_access(*READ)
def list_batches():
    scope, error = _list_scope()
    if error:
        return error
    rows = production.list_batches(
        scope, search_text(request.args), request.args.get("status", "").upper(),
        _int_arg("product_id"),
    )
    return ok([_batch_json(scope, r, full=False) for r in rows])


@production_api_bp.route("/production/history", methods=["GET"])
@api_access(*READ)
def history():
    scope, error = _list_scope()
    if error:
        return error
    rows = production.list_batches(scope, search_text(request.args), final_only=True,
                                   product_id=_int_arg("product_id"))
    return ok([_batch_json(scope, r, full=False) for r in rows])


@production_api_bp.route("/production/batches", methods=["POST"])
@api_access(*WRITE)
def create_batch():
    body = _body_or_400()
    status = str(body.get("status") or production.DRAFT).upper()
    if status not in production.EDITABLE:
        return _invalid({"status": "A new batch is created as DRAFT or PLANNED."})
    v = production.validate_batch(body, current_user.id)
    if v.errors:
        return _invalid(v.errors)
    batch_id = production.create_batch(current_user.id, current_user.id, v.data, status)
    return ok(_batch_json(current_user.id, production.get_batch(current_user.id, batch_id)), 201)


@production_api_bp.route("/production/batches/<int:batch_id>", methods=["GET"])
@api_access(*READ)
def get_batch(batch_id):
    scope, batch = _batch_scope(batch_id)
    return ok(_batch_json(scope, batch))


@production_api_bp.route("/production/batches/<int:batch_id>", methods=["PUT"])
@api_access(*WRITE)
def update_batch(batch_id):
    _own_batch(batch_id)
    body = _body_or_400()
    v = production.validate_batch(body, current_user.id)
    if v.errors:
        return _invalid(v.errors)
    production.update_batch(current_user.id, current_user.id, batch_id, v.data)
    return ok(_batch_json(current_user.id, production.get_batch(current_user.id, batch_id)))


@production_api_bp.route("/production/requirements", methods=["GET"])
@api_access(*READ)
def calculate_requirements():
    """Ingredients for ?formulation_id=&quantity=&unit= with stock availability."""
    scope, error = _list_scope()
    if error:
        return error
    formulation_id = _int_arg("formulation_id")
    formulation = formulation_id and get_formulation(scope, formulation_id)
    if not formulation:
        return fail("Formulation not found.", 404)
    quantity, unit, errors = parse_requirement_request(request.args, formulation)
    if errors:
        return _invalid(errors)
    return ok(_requirements_json(production.requirements(scope, formulation, quantity, unit)))


@production_api_bp.route("/production/batches/<int:batch_id>/requirements", methods=["GET"])
@api_access(*READ)
def batch_requirements(batch_id):
    scope, batch = _batch_scope(batch_id)
    formulation = get_formulation(scope, batch["formulation_id"])
    return ok(_requirements_json(production.requirements(
        scope, formulation, batch["planned_quantity"], batch["unit"], batch_id)))


@production_api_bp.route("/production/batches/<int:batch_id>/status", methods=["POST"])
@api_access(*WRITE)
def change_status(batch_id):
    """{"status": "PLANNED" | "IN_PROGRESS" | "CANCELLED", "reason": ..., "write_off": bool}"""
    _own_batch(batch_id)
    body = _body_or_400()
    status = str(body.get("status") or "").upper()
    mine = current_user.id
    if status == production.PLANNED:
        production.plan_batch(mine, mine, batch_id)
    elif status == production.IN_PROGRESS:
        production.start_batch(mine, mine, batch_id)
    elif status == production.CANCELLED:
        production.cancel_batch(mine, mine, batch_id, str(body.get("reason") or ""),
                                body.get("write_off") is True)
    elif status == production.COMPLETED:
        return _invalid({"status": "Complete a batch with POST .../complete."})
    else:
        return _invalid({"status": "Status must be PLANNED, IN_PROGRESS or CANCELLED."})
    return ok(_batch_json(mine, production.get_batch(mine, batch_id)))


@production_api_bp.route("/production/batches/<int:batch_id>/progress", methods=["PATCH"])
@api_access(*WRITE)
def update_progress(batch_id):
    _own_batch(batch_id)
    body = _body_or_400()
    note = body.get("note")
    production.update_progress(current_user.id, current_user.id, batch_id, body.get("progress"),
                               str(note)[:production.NOTE_MAX] if note else None)
    return ok(_batch_json(current_user.id, production.get_batch(current_user.id, batch_id), False))


@production_api_bp.route("/production/batches/<int:batch_id>/consumption", methods=["PUT"])
@api_access(*WRITE)
def record_consumption(batch_id):
    """{"items": [{"raw_material_id": 1, "actual_quantity": 41.5}, ...]} - no deduction."""
    _own_batch(batch_id)
    body = _body_or_400()
    values, errors = _consumption_values(body.get("items"), batch_id)
    if errors:
        return _invalid(errors)
    production.record_consumption(current_user.id, current_user.id, batch_id, values)
    return ok({"batch_id": batch_id,
               "requirements": _rows(production.consumption_lines(batch_id))})


@production_api_bp.route("/production/batches/<int:batch_id>/complete", methods=["POST"])
@api_access(*WRITE)
def complete(batch_id):
    """{"produced_quantity": 100, "consumption": [...], "note": ""}

    The batch becomes Pending Quality Test. Packaging ("packaging" or "buckets")
    is refused here (409): paint is packed only after quality approval."""
    _own_batch(batch_id)
    body = _body_or_400()
    produced = body.get("produced_quantity")
    packaging = body.get("packaging", [])
    if not isinstance(packaging, list) or not all(isinstance(p, dict) for p in packaging):
        return _invalid({"packaging": "packaging must be a list of {pack_size, packs}."})
    if isinstance(produced, bool):
        return _invalid({"packaging": "produced_quantity must be a number."})
    values = None
    if body.get("consumption") is not None:
        values, errors = _consumption_values(body.get("consumption"), batch_id)
        if errors:
            return _invalid(errors)
    note = body.get("note")
    buckets = body.get("buckets")
    if buckets is not None:
        if not isinstance(buckets, dict):
            return _invalid({"buckets": 'buckets must be an object such as {"20": 4, "10": 2}.'})
        from modules import packaging as bucket_packaging
        unknown = [k for k in buckets if str(k) not in {str(s) for s in bucket_packaging.BUCKET_SIZES}]
        if unknown:
            return _invalid({"buckets": "Bucket sizes are 1, 2, 4, 10 and 20 (litres)."})
        buckets = bucket_packaging.parse_counts({f"buckets_{k}": v for k, v in buckets.items()})
    production.complete_batch(current_user.id, current_user.id, batch_id, packaging,
                              str(note)[:200] if note else None, values, produced, buckets)
    return ok(_batch_json(current_user.id, production.get_batch(current_user.id, batch_id)))


# --- Inventory -------------------------------------------------------------------------
@production_api_bp.route("/inventory/raw-materials", methods=["GET"])
@api_access(*READ)
def raw_material_stock():
    scope, error = _list_scope()
    if error:
        return error
    rows = inventory.raw_material_inventory(
        scope, search_text(request.args), request.args.get("category", "").strip(),
        request.args.get("stock") == "low",
    )
    return ok(_rows(rows))


@production_api_bp.route("/inventory/low-stock", methods=["GET"])
@api_access(*READ)
def low_stock():
    scope, error = _list_scope()
    if error:
        return error
    return ok(_rows(inventory.raw_material_inventory(scope, low_only=True)))


@production_api_bp.route("/inventory/finished-goods", methods=["GET"])
@api_access(*READ)
def finished_goods():
    """Stock per product and pack size; ``?view=lots`` lists every batch lot."""
    scope, error = _list_scope()
    if error:
        return error
    q, product_id = search_text(request.args), _int_arg("product_id")
    if request.args.get("view") == "lots":
        return ok(_rows(inventory.finished_goods_lots(scope, product_id=product_id, q=q)))
    return ok(_rows(inventory.finished_goods_summary(scope, product_id, q)))


@production_api_bp.route("/inventory/movements", methods=["GET"])
@api_access(*READ)
def stock_movements():
    scope, error = _list_scope()
    if error:
        return error
    size = min(_int_arg("page_size") or inventory.MOVEMENTS_PAGE_SIZE, 200)
    page = max(_int_arg("page") or 1, 1)
    rows, total = inventory.movements(
        scope, item_type=request.args.get("item_type", "").upper(),
        movement_type=request.args.get("type", "").upper(),
        raw_material_id=_int_arg("material_id"), product_id=_int_arg("product_id"),
        batch_id=_int_arg("batch_id"), q=search_text(request.args),
        limit=size, offset=(page - 1) * size,
    )
    return ok({"total": total, "page": page, "page_size": size, "movements": _rows(rows)})


@production_api_bp.route("/inventory/adjustments", methods=["POST"])
@api_access(*WRITE)
def adjust_stock():
    """{"raw_material_id": 1, "direction": "IN" | "OUT", "quantity": 5, "reason": "..."}"""
    body = _body_or_400()
    material_id = body.get("raw_material_id")
    v = inventory.validate_adjustment(body)
    if isinstance(material_id, bool) or not isinstance(material_id, int):
        v.error("raw_material_id", "Choose one of your raw materials.")
    if v.errors:
        return _invalid(v.errors)
    balance = inventory.adjust_raw_material(
        current_user.id, current_user.id, material_id, v.data["direction"], v.data["quantity"],
        v.data["reason"],
    )
    rows, _ = inventory.movements(current_user.id, raw_material_id=material_id, limit=1)
    return ok({"raw_material_id": material_id, "balance": float(balance),
               "movement": jsonable(rows[0])}, 201)


@production_api_bp.route("/inventory/batches/<int:batch_id>", methods=["GET"])
@api_access(*READ)
def batch_inventory(batch_id):
    """Batch-wise inventory: the lots a batch produced and every movement it caused."""
    scope, batch = _batch_scope(batch_id)
    rows, _ = inventory.movements(scope, batch_id=batch_id, limit=500)
    return ok({
        "batch_id": batch_id, "batch_code": batch["batch_code"], "status": batch["status"],
        "finished_goods": _rows(inventory.finished_goods_lots(scope, batch_id=batch_id)),
        "movements": _rows(rows),
    })


# --- Costs -----------------------------------------------------------------------------
def _date_range():
    date_from, e1 = costs.parse_date(request.args.get("from"))
    date_to, e2 = costs.parse_date(request.args.get("to"))
    errors = {k: m for k, m in (("from", e1), ("to", e2)) if m}
    return date_from, date_to, errors


@production_api_bp.route("/costs/batches", methods=["GET"])
@api_access(*READ)
def batch_costs():
    scope, error = _list_scope()
    if error:
        return error
    date_from, date_to, errors = _date_range()
    if errors:
        return _invalid(errors)
    status = request.args.get("status", "").upper()
    rows = costs.batch_costs(scope, search_text(request.args),
                             status if status in production.STATUSES else "",
                             _int_arg("product_id"), date_from, date_to)
    return ok(_rows(rows))


@production_api_bp.route("/costs/batches/<int:batch_id>", methods=["GET"])
@api_access(*READ)
def batch_cost(batch_id):
    scope, _ = _batch_scope(batch_id)
    return ok(_cost_json(costs.breakdown(scope, batch_id)))


@production_api_bp.route("/costs/batches/<int:batch_id>/expenses", methods=["POST"])
@api_access(*WRITE)
def add_expense(batch_id):
    """{"category": "LABOUR", "amount": 1000, "description": "", "expense_date": "2026-12-01"}"""
    _own_batch(batch_id)
    body = _body_or_400()
    v = costs.validate_expense(body)
    if v.errors:
        return _invalid(v.errors)
    expense_id = costs.add_expense(current_user.id, current_user.id, batch_id, v.data)
    data = _cost_json(costs.breakdown(current_user.id, batch_id))
    data["expense_id"] = expense_id
    return ok(data, 201)


@production_api_bp.route("/costs/expenses/<int:expense_id>", methods=["DELETE"])
@api_access(*WRITE)
def delete_expense(expense_id):
    batch_id = costs.delete_expense(current_user.id, current_user.id, expense_id)
    return ok(_cost_json(costs.breakdown(current_user.id, batch_id)))


@production_api_bp.route("/costs/reports", methods=["GET"])
@api_access(*READ)
def cost_report():
    scope, error = _list_scope()
    if error:
        return error
    date_from, date_to, errors = _date_range()
    if errors:
        return _invalid(errors)
    data = costs.report(scope, date_from, date_to)
    return ok({
        "totals": jsonable(data["totals"]),
        "components": [{"label": label, "amount": float(v)} for label, v in data["components"]],
        "monthly": _rows(data["monthly"]),
        "by_product": _rows(data["by_product"]),
        "cancelled": jsonable(data["cancelled"]),
    })


# --- Dashboard -------------------------------------------------------------------------
@production_api_bp.route("/dashboard/charts", methods=["GET"])
@api_access(*READ)
def charts():
    scope, error = _list_scope()
    if error:
        return error
    return ok(production.charts(scope))

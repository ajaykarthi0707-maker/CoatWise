"""Phase 6 REST API: orders, stock reservation, dispatch and distributor stock.

Same conventions as the Phase 3-5 APIs (modules/manufacturer_api.py): the
normal sign-in session, the CSRF token in an ``X-CSRFToken`` header for
changes, and ``{"success": ..., "data" | "error": ...}`` responses.

Access:
  * Distributors and dealers place orders, cancel their own eligible orders
    and confirm delivery. Distributors also manage their stock prices.
  * Manufacturers (for distributor orders) and distributors (for dealer
    orders) accept, reject, process and dispatch the orders they received.
  * Admin reads every order (never changes one).
  * Anyone else - and any order a user is not a party to - gets 403 / 404.
"""
from flask import Blueprint, request
from flask_login import current_user

from modules import distributor_stock, orders
from modules.catalog_common import (
    MAX_PRICE,
    PRICE_PLACES,
    CatalogError,
    jsonable,
    parse_number,
    search_text,
)
from modules.manufacturer_api import api_access, fail, ok
from modules.role_management import (ROLE_ADMIN, ROLE_DEALER, ROLE_DISTRIBUTOR, ROLE_MANUFACTURER,
                                     role_label)

orders_api_bp = Blueprint("orders_api", __name__, url_prefix="/api")

EVERYONE = (ROLE_MANUFACTURER, ROLE_DISTRIBUTOR, ROLE_DEALER, ROLE_ADMIN)
BUYERS = (ROLE_DISTRIBUTOR, ROLE_DEALER)
SUPPLIERS = (ROLE_MANUFACTURER, ROLE_DISTRIBUTOR)


def _body():
    return request.get_json(silent=True) or {}


def _order(number):
    order = orders.get_order(number=number)
    if order is None or not orders.can_view(order, current_user):
        raise CatalogError("Order not found.", http_status=404)
    return order


def _order_json(order, full=False):
    data = jsonable(order)
    if full:
        data["items"] = [jsonable(i) for i in orders.order_items(order["id"])]
        data["allocations"] = [jsonable(a) for a in orders.allocations(order["id"])]
        events = orders.history(order["id"])
        data["history"] = [jsonable(e) for e in events]
        data["tracking"] = [jsonable(s) for s in orders.tracking_steps(order, events)]
        dispatch = orders.dispatch_for(order["id"])
        data["dispatch"] = jsonable(dispatch) if dispatch else None
    return data


def _done(order_id, status=200):
    return ok(_order_json(orders.get_order(order_id), full=True), status)


# --- Catalogue -----------------------------------------------------------------------------
@orders_api_bp.route("/orders/suppliers")
@api_access(*BUYERS)
def suppliers():
    return ok([jsonable(s) for s in orders.suppliers_for(current_user.role)])


@orders_api_bp.route("/orders/catalogue")
@api_access(*BUYERS)
def catalogue():
    """Items a supplier offers now (``?supplier_id=``); dealers may omit it to see all."""
    supplier_id = request.args.get("supplier_id", type=int)
    if current_user.role == ROLE_DEALER and supplier_id is None:
        return ok([jsonable(r) for r in orders.dealer_catalogue(search_text(request.args))])
    supplier_role = orders.ORDER_PARTIES[orders.BUYER_ORDER_TYPE[current_user.role]][1]
    if supplier_id is None or not orders._approved_user(supplier_id, supplier_role):
        return fail(f"Give the supplier_id of an approved {role_label(supplier_role).lower()}.", 400,
                    {"supplier_id": "Choose a supplier."})
    rows = orders.offered_items(supplier_id, supplier_role, q=search_text(request.args))
    return ok([jsonable(r) for r in rows])


# --- Orders -----------------------------------------------------------------------------------
@orders_api_bp.route("/orders", methods=["GET"])
@api_access(*EVERYONE)
def list_orders():
    """``?direction=incoming`` (received as supplier) or ``outgoing`` (placed as buyer);
    ``?status=PENDING|ACTIVE|DELIVERED|REJECTED|CANCELLED``; ``?q=``."""
    group = (request.args.get("status") or "").upper()
    q = search_text(request.args)
    if current_user.role == ROLE_ADMIN:
        rows = orders.list_orders(group=group, q=q,
                                  order_type=request.args.get("type", ""))
    else:
        direction = request.args.get("direction") or (
            "incoming" if current_user.role == ROLE_MANUFACTURER else "outgoing")
        if direction == "incoming" and current_user.role in SUPPLIERS:
            rows = orders.list_orders(supplier_id=current_user.id, group=group, q=q)
        elif direction == "outgoing" and current_user.role in BUYERS:
            rows = orders.list_orders(buyer_id=current_user.id, group=group, q=q)
        else:
            return fail("direction must be 'incoming' for suppliers or 'outgoing' for buyers.",
                        400, {"direction": "Not available for your role."})
    return ok([_order_json(r) for r in rows])


@orders_api_bp.route("/orders", methods=["POST"])
@api_access(*BUYERS)
def place():
    body = _body()
    v = orders.validate_order(body, body.get("items"))
    if v.errors:
        return fail("Validation failed.", 400, v.errors)
    order_id = orders.place_order({"id": current_user.id, "role": current_user.role,
                                   "company_address": current_user.company_address}, v.data)
    return _done(order_id, 201)


@orders_api_bp.route("/orders/<number>")
@api_access(*EVERYONE)
def get(number):
    return ok(_order_json(_order(number), full=True))


@orders_api_bp.route("/orders/<number>/history")
@api_access(*EVERYONE)
def get_history(number):
    order = _order(number)
    events = orders.history(order["id"])
    return ok({"history": [jsonable(e) for e in events],
               "tracking": [jsonable(s) for s in orders.tracking_steps(order, events)]})


def _supplier_action(number, run):
    order = _order(number)
    if current_user.id != order["supplier_id"]:
        return fail("Only the supplier of this order can do that.", 403)
    run(order)
    return _done(order["id"])


def _buyer_action(number, run):
    order = _order(number)
    if current_user.id != order["buyer_id"]:
        return fail("Only the buyer of this order can do that.", 403)
    run(order)
    return _done(order["id"])


@orders_api_bp.route("/orders/<number>/accept", methods=["POST"])
@api_access(*SUPPLIERS)
def accept(number):
    return _supplier_action(number, lambda o: orders.accept_order(
        current_user.id, current_user.id, o["id"]))


@orders_api_bp.route("/orders/<number>/reject", methods=["POST"])
@api_access(*SUPPLIERS)
def reject(number):
    reason = str(_body().get("reason") or "").strip()
    if not reason:
        return fail("Validation failed.", 400, {"reason": "Enter the reason for rejecting."})
    return _supplier_action(number, lambda o: orders.reject_order(
        current_user.id, current_user.id, o["id"], reason[:orders.REASON_MAX]))


@orders_api_bp.route("/orders/<number>/cancel", methods=["POST"])
@api_access(*BUYERS)
def cancel(number):
    reason = str(_body().get("reason") or "").strip()[:orders.REASON_MAX]
    return _buyer_action(number, lambda o: orders.cancel_order(
        current_user.id, current_user.id, o["id"], reason or None))


@orders_api_bp.route("/orders/<number>/cancel-request", methods=["POST"])
@api_access(*BUYERS)
def cancel_request(number):
    """Ask the supplier to cancel a confirmed order (``reason`` required)."""
    reason = str(_body().get("reason") or "").strip()
    return _buyer_action(number, lambda o: orders.request_cancellation(
        current_user.id, current_user.id, o["id"], reason))


@orders_api_bp.route("/orders/<number>/cancel-request/<decision>", methods=["POST"])
@api_access(*SUPPLIERS)
def cancel_decide(number, decision):
    """Approve or reject a cancellation request (rejecting needs ``response``)."""
    if decision not in ("approve", "reject"):
        return fail("Not found.", 404)
    response = str(_body().get("response") or "").strip()
    return _supplier_action(number, lambda o: orders.decide_cancellation(
        current_user.id, current_user.id, o["id"], decision == "approve", response))


@orders_api_bp.route("/orders/<number>/process", methods=["POST"])
@api_access(*SUPPLIERS)
def process(number):
    return _supplier_action(number, lambda o: orders.start_processing(
        current_user.id, current_user.id, o["id"]))


@orders_api_bp.route("/orders/<number>/dispatch", methods=["POST", "PUT"])
@api_access(*SUPPLIERS)
def dispatch(number):
    """POST creates the dispatch record; PUT changes details and/or moves its status
    forward (``status``: READY_FOR_DISPATCH, DISPATCHED, IN_TRANSIT, DELIVERED)."""
    v = orders.validate_dispatch(_body())
    if v.errors:
        return fail("Validation failed.", 400, v.errors)
    if request.method == "POST":
        return _supplier_action(number, lambda o: orders.create_dispatch(
            current_user.id, current_user.id, o["id"], v.data))
    return _supplier_action(number, lambda o: orders.update_dispatch(
        current_user.id, current_user.id, o["id"], v.data))


@orders_api_bp.route("/orders/<number>/confirm-delivery", methods=["POST"])
@api_access(*BUYERS)
def confirm_delivery(number):
    return _buyer_action(number, lambda o: orders.confirm_delivery(
        current_user.id, current_user.id, o["id"]))


@orders_api_bp.route("/orders/stats")
@api_access(*EVERYONE)
def stats():
    if current_user.role == ROLE_ADMIN:
        data = orders.admin_stats()
        data["order_value"] = float(data["order_value"])
        return ok(data)
    data = {}
    if current_user.role in SUPPLIERS:
        data["received"] = orders.stats_as_supplier(current_user.id)
    if current_user.role in BUYERS:
        data["placed"] = orders.stats_as_buyer(current_user.id)
    return ok(data)


# --- Dispatches and distributor stock -----------------------------------------------------------
@orders_api_bp.route("/dispatches")
@api_access(ROLE_MANUFACTURER, ROLE_DISTRIBUTOR, ROLE_ADMIN)
def dispatches():
    supplier = None if current_user.role == ROLE_ADMIN else current_user.id
    status = (request.args.get("status") or "").upper()
    return ok([jsonable(d) for d in orders.list_dispatches(supplier, status,
                                                           search_text(request.args))])


@orders_api_bp.route("/distributor/stock")
@api_access(ROLE_DISTRIBUTOR)
def stock():
    mine = current_user.id
    return ok({"summary": [jsonable(r) for r in distributor_stock.summary(
                   mine, search_text(request.args))],
               "lots": [jsonable(r) for r in distributor_stock.lots(mine)],
               "stats": distributor_stock.stats(mine)})


@orders_api_bp.route("/distributor/stock/movements")
@api_access(ROLE_DISTRIBUTOR)
def stock_movements():
    return ok([jsonable(r) for r in distributor_stock.movements(current_user.id, 200)])


@orders_api_bp.route("/distributor/stock/price", methods=["PUT"])
@api_access(ROLE_DISTRIBUTOR)
def stock_price():
    body = _body()
    errors = {}
    price, problem = parse_number(body.get("selling_price"), "Selling price",
                                  places=PRICE_PLACES, maximum=MAX_PRICE)
    if problem:
        errors["selling_price"] = problem
    product_id = body.get("product_id")
    if isinstance(product_id, bool) or not isinstance(product_id, int):
        errors["product_id"] = "product_id must be a whole number."
    pack_size = str(body.get("pack_size") or "").strip()
    if not pack_size:
        errors["pack_size"] = "pack_size is required."
    if errors:
        return fail("Validation failed.", 400, errors)
    distributor_stock.set_selling_price(current_user.id, product_id, pack_size, price)
    return ok({"product_id": product_id, "pack_size": pack_size,
               "selling_price": float(price)})

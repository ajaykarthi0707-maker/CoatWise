"""Phase 6 pages: orders, stock reservation, dispatch and order tracking.

* Manufacturer - incoming orders from distributors, dispatch management.
* Distributor  - orders from dealers, its own orders to manufacturers, its
  stock (with the prices dealers pay) and deliveries.
* Dealer       - available products, placing orders, order history/tracking.
* Admin        - every order and dispatch, read-only.

An order page (/orders/<order number>) is shared: its buyer, its supplier and
the Admin can open it; anyone else gets 404.
"""
from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from modules import distributor_stock, orders, payments, report_export
from modules.catalog_common import (
    expiry_counts,
    expiry_filter,
    keep_expiry,
    keep,
    product_filters,
    MAX_PRICE,
    PRICE_PLACES,
    CatalogError,
    fmt_money,
    parse_number,
    search_text,
)
from modules.role_management import (
    ROLE_ADMIN,
    ROLE_DEALER,
    ROLE_DISTRIBUTOR,
    ROLE_MANUFACTURER,
    role_required,
)

orders_bp = Blueprint("orders", __name__)

SUPPLIER_ROLES = (ROLE_MANUFACTURER, ROLE_DISTRIBUTOR)
STATUS_ICONS = {
    "PENDING": "receipt", "ACCEPTED": "hand-thumbs-up", "STOCK_RESERVED": "lock",
    "PROCESSING": "gear", "READY_FOR_DISPATCH": "box-seam", "DISPATCHED": "truck",
    "IN_TRANSIT": "signpost-split", "DELIVERED": "house-check", "REJECTED": "x-octagon",
    "CANCELLED": "x-circle",
}
BUYER_ROLES = (ROLE_DISTRIBUTOR, ROLE_DEALER)


def _int(value):
    text = str(value if value is not None else "").strip()
    return int(text) if text.isdigit() and len(text) < 10 else None


def _group():
    value = (request.args.get("status") or "").upper()
    return value if value in orders.FILTER_GROUPS else ""


def _order_or_404(number):
    order = orders.get_order(number=number)
    if order is None or not orders.can_view(order, current_user):
        abort(404)
    return order


def _back_url(order):
    """Where the order page's back link goes for the signed-in user."""
    if current_user.role == ROLE_ADMIN:
        return url_for("orders.admin_orders"), "All orders"
    if current_user.id == order["supplier_id"]:
        if current_user.role == ROLE_MANUFACTURER:
            return url_for("orders.manufacturer_orders"), "Order Management"
        return url_for("orders.distributor_orders"), "Orders"
    if current_user.role == ROLE_DISTRIBUTOR:
        return url_for("orders.distributor_orders", view="purchases"), "Orders"
    return url_for("orders.dealer_orders"), "Order History"


# --- Order lists ---------------------------------------------------------------------------
def _list_page(title, subtitle, rows, stats, list_endpoint, perspective, *, view=None,
               new_order_url=None, tabs=None, customer=False):
    groups = orders.CUSTOMER_LABELS if customer else orders.DISPLAY_LABELS
    tile_keys = (["PENDING", "CONFIRMED", "DISPATCHED", "DELIVERED"] if customer
                 else ["PENDING", "ACCEPTED", "DISPATCHED", "DELIVERED"])
    return render_template(
        "orders/list.html", title=title, subtitle=subtitle, orders_list=rows, stats=stats,
        list_endpoint=list_endpoint, perspective=perspective, view=view, q=search_text(request.args),
        group=_group(), groups=groups, tile_keys=tile_keys, new_order_url=new_order_url,
        tabs=tabs, status_labels=orders.STATUS_LABELS, customer=customer,
    )


@orders_bp.route("/manufacturer/orders")
@role_required(ROLE_MANUFACTURER)
def manufacturer_orders():
    rows = orders.list_orders(supplier_id=current_user.id, group=_group(),
                              q=search_text(request.args))
    return _list_page(
        "Order Management",
        "Orders from dealers. Accepting an order reserves its packs from free finished "
        "paint stock; dispatching deducts them.",
        rows, orders.stats_as_supplier(current_user.id), "orders.manufacturer_orders",
        "supplier")


@orders_bp.route("/distributor/orders")
@role_required(ROLE_DISTRIBUTOR)
def distributor_orders():
    view = "purchases" if request.args.get("view") == "purchases" else "incoming"
    tabs = [("incoming", "Orders from customers"), ("purchases", "My orders to manufacturers")]
    if view == "purchases":
        rows = orders.list_orders(buyer_id=current_user.id, group=_group(),
                                  q=search_text(request.args))
        return _list_page(
            "Orders", "Orders you placed with manufacturers. Delivered packs are added to your "
            "stock.", rows, orders.stats_as_buyer(current_user.id), "orders.distributor_orders",
            "buyer", view=view, new_order_url=url_for("orders.distributor_new_order"), tabs=tabs)
    rows = orders.list_orders(supplier_id=current_user.id, group=_group(),
                              q=search_text(request.args))
    return _list_page(
        "Orders", "Orders from customers. Accepting an order reserves packs from your free stock.",
        rows, orders.stats_as_supplier(current_user.id), "orders.distributor_orders", "supplier",
        view=view, new_order_url=url_for("orders.distributor_new_order"), tabs=tabs)


@orders_bp.route("/dealer/order-history")
@role_required(ROLE_DEALER)
def dealer_orders():
    rows = orders.list_orders(buyer_id=current_user.id, group=_group(),
                              q=search_text(request.args))
    return _list_page(
        "My Orders", "Your orders, their status and invoices. Reorder repeats an earlier order.",
        rows, orders.stats_as_buyer(current_user.id), "orders.dealer_orders", "buyer",
        new_order_url=url_for("orders.dealer_products"), customer=True)


# --- Placing orders -------------------------------------------------------------------------
def _new_order_page(template_title, endpoint):
    suppliers = orders.suppliers_for(current_user.role)
    supplier_role = orders.ORDER_PARTIES[orders.BUYER_ORDER_TYPE[current_user.role]][1]
    source = request.form if request.method == "POST" else request.args
    supplier_id = _int(source.get("supplier_id"))
    reorder, quantities = None, {}
    if request.method == "GET" and request.args.get("reorder"):
        earlier = orders.get_order(number=request.args["reorder"].strip()[:30])
        if earlier is None or earlier["buyer_id"] != current_user.id:
            abort(404)
        supplier_id = earlier["supplier_id"]
        reorder = {"number": earlier["order_number"], "lines": orders.reorder_lines(earlier)}
        quantities = {f"{l['product_id']}|{l['pack_size']}": min(l["quantity"], l["free"])
                      for l in reorder["lines"] if l["free"]}
    if supplier_id is None and len(suppliers) == 1:
        supplier_id = suppliers[0]["id"]
    supplier = next((s for s in suppliers if s["id"] == supplier_id), None)
    items = (orders.offered_items(supplier["id"], supplier_role, q=search_text(request.args))
             if supplier else [])
    form, errors = request.form.to_dict() if request.method == "POST" else {}, {}
    if request.method == "POST":
        lines = [{"product_id": p, "pack_size": s, "quantity": q} for p, s, q in zip(
            request.form.getlist("product_id"), request.form.getlist("pack_size"),
            request.form.getlist("quantity"))]
        quantities = {f"{line['product_id']}|{line['pack_size']}": line["quantity"]
                      for line in lines}
        v = orders.validate_order(request.form, lines)
        errors = v.errors
        if not errors:
            try:
                order_id = orders.place_order(_me(), v.data)
            except CatalogError as exc:
                errors = {exc.field or "items": exc.message}
            else:
                order = orders.get_order(order_id)
                flash(f"Order {order['order_number']} has been placed with "
                      f"{order['supplier_name']}. It is pending until they accept it.",
                      "success")
                return redirect(url_for("orders.detail", number=order["order_number"]))
        flash("Please correct the highlighted fields and try again.", "danger")
    return render_template(
        "orders/new.html", title=template_title, endpoint=endpoint, suppliers=suppliers,
        supplier=supplier, items=items, form=form, errors=errors, quantities=quantities,
        supplier_role=supplier_role, q=search_text(request.args),
        default_address=current_user.company_address, reorder=reorder,
    ), (400 if errors else 200)


def _me():
    return {"id": current_user.id, "role": current_user.role,
            "company_address": current_user.company_address}


@orders_bp.route("/distributor/orders/new", methods=["GET", "POST"])
@role_required(ROLE_DISTRIBUTOR)
def distributor_new_order():
    return _new_order_page("Order from a manufacturer", "orders.distributor_new_order")


@orders_bp.route("/dealer/place-order", methods=["GET", "POST"])
@role_required(ROLE_DEALER)
def dealer_new_order():
    return _new_order_page("Place an order", "orders.dealer_new_order")


@orders_bp.route("/dealer/products")
@role_required(ROLE_DEALER)
def dealer_products():
    """Browse Products: one row per paint product that dealers have in stock."""
    q = search_text(request.args)
    categories = sorted({row["category"] for row in orders.dealer_catalogue()})
    category = request.args.get("category", "").strip()
    if category not in categories:
        category = ""
    # Customers only see products in stock, so the stock filter offers in / low.
    filters = product_filters(request.args, allowed=("in", "low"))
    return render_template(
        "orders/catalogue.html", products=keep(orders.customer_catalogue(q, category), filters, free_key="free",
                      price_key="max_price", low_price_key="min_price"),
        filters=filters,
        categories=categories, q=q, category=category,
    )


@orders_bp.route("/dealer/products/<int:product_id>")
@role_required(ROLE_DEALER)
def dealer_product(product_id):
    product = orders.customer_product(product_id)
    if product is None:
        abort(404)
    return render_template("orders/product.html", product=product)


@orders_bp.route("/dealer/track-orders")
@role_required(ROLE_DEALER)
def dealer_tracking():
    """Orders in progress (and the latest deliveries) with their four tracking steps."""
    rows = [o for o in orders.list_orders(buyer_id=current_user.id, limit=60)
            if o["status"] not in (orders.REJECTED, orders.CANCELLED)][:20]
    for o in rows:
        o["steps"] = orders.customer_steps(o, orders.history(o["id"]))
    return render_template("orders/tracking.html", orders_list=rows)


@orders_bp.route("/dealer/notifications")
@role_required(ROLE_DEALER)
def dealer_notifications():
    # The customer's Notifications menu item opens the shared notification centre.
    from modules.notifications import render_centre
    return render_centre()


@orders_bp.route("/distributor/customers")
@role_required(ROLE_DISTRIBUTOR)
def distributor_customers():
    """My Customers (read-only): customers who have ordered from this dealer."""
    return render_template("orders/customers.html",
                           customers=orders.dealer_customers(current_user.id))


# --- The order page and its actions ---------------------------------------------------------
@orders_bp.route("/orders/<number>")
@login_required
def detail(number):
    order = _order_or_404(number)
    events = orders.history(order["id"])
    back_url, back_label = _back_url(order)
    return render_template(
        "orders/detail.html", order=order, items=orders.order_items(order["id"]),
        allocations=orders.allocations(order["id"]), events=events,
        steps=(orders.customer_steps(order, events) if _customer_view(order)
               else orders.simple_steps(order, events)),
        dispatch=orders.dispatch_for(order["id"]), customer=_customer_view(order),
        is_supplier=current_user.id == order["supplier_id"],
        is_buyer=current_user.id == order["buyer_id"],
        back_url=back_url, back_label=back_label,
        status_labels=orders.STATUS_LABELS, dispatch_labels=orders.DISPATCH_LABELS,
        dispatch_flow=orders.DISPATCH_FLOW, cancellable=orders.CANCELLABLE,
        cancel_requestable=orders.CANCEL_REQUESTABLE,
        cancel_labels=orders.CANCEL_REQUEST_LABELS,
        rejectable=orders.REJECTABLE, errors={}, status_icons=STATUS_ICONS,
        payment=payments.paid_payment(order["id"]),
        pay_problem=payments.payable(order, current_user),
        payment_labels=payments.ORDER_PAYMENT_LABELS,
        payment_state=payments.order_payment_state(order),
    )


def _customer_view(order):
    return current_user.role == ROLE_DEALER and current_user.id == order["buyer_id"]


def _own_customer_order(number):
    order = _order_or_404(number)
    if not _customer_view(order):
        abort(404)
    return order


@orders_bp.route("/orders/<number>/reorder")
@role_required(ROLE_DEALER)
def reorder(number):
    """Open a new order pre-filled with an earlier order's products and quantities."""
    order = _own_customer_order(number)
    lines = orders.reorder_lines(order)
    if not any(line["free"] for line in lines):
        flash(f"The products of order {order['order_number']} are not available from "
              f"{order['supplier_name']} right now.", "warning")
        return redirect(url_for("orders.detail", number=order["order_number"]))
    return redirect(url_for("orders.dealer_new_order", reorder=order["order_number"]))


@orders_bp.route("/orders/<number>/invoice.pdf")
@role_required(ROLE_DEALER)
def invoice(number):
    """The customer's PDF invoice for one of its own orders."""
    order = _own_customer_order(number)
    if order["status"] in (orders.REJECTED, orders.CANCELLED):
        flash(f"Order {order['order_number']} was {order['status'].lower()}; it has no invoice.",
              "warning")
        return redirect(url_for("orders.detail", number=order["order_number"]))
    pdf = report_export.invoice_pdf(order, orders.order_items(order["id"]),
                                     payments.paid_payment(order["id"]))
    name = report_export.invoice_number(order)
    return Response(pdf, mimetype="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})


def _action(number, run, success, role_check):
    order = _order_or_404(number)
    if not role_check(order):
        abort(404)
    try:
        run(order)
    except CatalogError as exc:
        flash(exc.message, "danger")
    else:
        flash(success.format(number=order["order_number"]), "success")
    return redirect(url_for("orders.detail", number=order["order_number"]))


def _supplier(order):
    return current_user.role in SUPPLIER_ROLES and current_user.id == order["supplier_id"]


def _buyer(order):
    return current_user.role in BUYER_ROLES and current_user.id == order["buyer_id"]


@orders_bp.route("/orders/<number>/accept", methods=["POST"])
@role_required(*SUPPLIER_ROLES)
def accept(number):
    return _action(number, lambda o: orders.accept_order(current_user.id, current_user.id, o["id"]),
                   "Order {number} accepted. Its stock is now reserved.", _supplier)


@orders_bp.route("/orders/<number>/reject", methods=["POST"])
@role_required(*SUPPLIER_ROLES)
def reject(number):
    reason = (request.form.get("reason") or "").strip()

    def run(order):
        if not reason:
            raise CatalogError("Enter the reason for rejecting the order.")
        orders.reject_order(current_user.id, current_user.id, order["id"],
                            reason[:orders.REASON_MAX])
    return _action(number, run, "Order {number} has been rejected.", _supplier)


@orders_bp.route("/orders/<number>/cancel", methods=["POST"])
@role_required(*BUYER_ROLES)
def cancel(number):
    reason = (request.form.get("reason") or "").strip()[:orders.REASON_MAX]
    return _action(number, lambda o: orders.cancel_order(current_user.id, current_user.id,
                                                         o["id"], reason or None),
                   "Order {number} has been cancelled.", _buyer)


@orders_bp.route("/orders/<number>/cancel-request", methods=["POST"])
@role_required(*BUYER_ROLES)
def cancel_request(number):
    reason = (request.form.get("reason") or "").strip()
    return _action(number, lambda o: orders.request_cancellation(
        current_user.id, current_user.id, o["id"], reason),
        "Your cancellation request for order {number} was sent to the seller.", _buyer)


@orders_bp.route("/orders/<number>/cancel-request/<decision>", methods=["POST"])
@role_required(*SUPPLIER_ROLES)
def cancel_decide(number, decision):
    if decision not in ("approve", "reject"):
        abort(404)
    response = (request.form.get("response") or "").strip()
    return _action(number, lambda o: orders.decide_cancellation(
        current_user.id, current_user.id, o["id"], decision == "approve", response),
        "Order {number} was cancelled and its reserved stock released."
        if decision == "approve" else "The cancellation request for order {number} was rejected.",
        _supplier)


@orders_bp.route("/orders/<number>/process", methods=["POST"])
@role_required(*SUPPLIER_ROLES)
def process(number):
    return _action(number, lambda o: orders.start_processing(current_user.id, current_user.id,
                                                             o["id"]),
                   "Order {number} is now being processed.", _supplier)


def _dispatch_form(number, create):
    order = _order_or_404(number)
    if not _supplier(order):
        abort(404)
    v = orders.validate_dispatch(request.form)
    if v.errors:
        for message in v.errors.values():
            flash(message, "danger")
        return redirect(url_for("orders.detail", number=number) + "#dispatch")
    try:
        if create:
            orders.create_dispatch(current_user.id, current_user.id, order["id"], v.data)
        else:
            orders.update_dispatch(current_user.id, current_user.id, order["id"], v.data)
    except CatalogError as exc:
        flash(exc.message, "danger")
    else:
        updated = orders.get_order(order["id"])
        flash(f"Dispatch {updated['dispatch_number']}: "
              f"{orders.DISPATCH_LABELS[updated['dispatch_status']].lower()}.", "success")
    return redirect(url_for("orders.detail", number=number) + "#dispatch")


@orders_bp.route("/orders/<number>/dispatch", methods=["POST"])
@role_required(*SUPPLIER_ROLES)
def create_dispatch(number):
    return _dispatch_form(number, create=True)


@orders_bp.route("/orders/<number>/dispatch/update", methods=["POST"])
@role_required(*SUPPLIER_ROLES)
def update_dispatch(number):
    return _dispatch_form(number, create=False)


@orders_bp.route("/orders/<number>/confirm-delivery", methods=["POST"])
@role_required(*BUYER_ROLES)
def confirm_delivery(number):
    return _action(number, lambda o: orders.confirm_delivery(current_user.id, current_user.id,
                                                             o["id"]),
                   "Delivery of order {number} confirmed.", _buyer)


# --- Dispatch lists -------------------------------------------------------------------------
def _dispatch_page(title, endpoint, incoming=None):
    status = (request.args.get("status") or "").upper()
    if status not in orders.DISPATCH_LABELS:
        status = ""
    return render_template(
        "orders/dispatches.html", title=title, endpoint=endpoint,
        dispatches=orders.list_dispatches(current_user.id, status, search_text(request.args)),
        status=status, q=search_text(request.args), dispatch_labels=orders.DISPATCH_LABELS,
        incoming=incoming, status_labels=orders.STATUS_LABELS,
    )


@orders_bp.route("/manufacturer/dispatches")
@role_required(ROLE_MANUFACTURER)
def manufacturer_dispatches():
    return _dispatch_page("Dispatch Management", "orders.manufacturer_dispatches")


@orders_bp.route("/distributor/deliveries")
@role_required(ROLE_DISTRIBUTOR)
def distributor_deliveries():
    return _dispatch_page("Deliveries", "orders.distributor_deliveries",
                          incoming=orders.incoming_shipments(current_user.id))


# --- Distributor stock ----------------------------------------------------------------------
@orders_bp.route("/distributor/inventory")
@role_required(ROLE_DISTRIBUTOR)
def distributor_inventory():
    mine = current_user.id
    filters = product_filters(request.args)
    all_lots = distributor_stock.lots(mine)
    rows = distributor_stock.summary(mine, search_text(request.args))
    categories = sorted({r["category"] for r in rows})
    category = request.args.get("category", "").strip()
    category = category if category in categories else ""
    if category:
        rows = [r for r in rows if r["category"] == category]
    return render_template(
        "orders/distributor_stock.html",
        summary=keep(rows, filters, free_key="available", price_key="selling_price"),
        filters=filters, categories=categories, category=category,
        expiry=expiry_filter(request.args),
        lots=keep_expiry(all_lots, expiry_filter(request.args)),
        expiry_counts=expiry_counts(all_lots, stock_key="quantity_available"),
        movements=distributor_stock.movements(mine, 30),
        stats=distributor_stock.stats(mine), q=search_text(request.args),
    )


@orders_bp.route("/distributor/stock-inventory")
@role_required(ROLE_DISTRIBUTOR)
def distributor_stock_list():
    """Inventory: the dealer's own paint, per batch and bucket size, with what can be sold."""
    q = search_text(request.args)
    status = request.args.get("status", "").strip()
    status = status if status in distributor_stock.STOCK_STATUSES else ""
    everything = distributor_stock.inventory(current_user.id)
    rows = distributor_stock.inventory(current_user.id, q, status) if (q or status) else everything
    return render_template(
        "orders/distributor_inventory.html", rows=rows, q=q, status=status,
        statuses=distributor_stock.STOCK_STATUSES, low_packs=distributor_stock.INVENTORY_LOW_PACKS,
        totals=distributor_stock.inventory_totals(everything), has_stock=bool(everything))


@orders_bp.route("/distributor/inventory/price", methods=["POST"])
@role_required(ROLE_DISTRIBUTOR)
def distributor_price():
    product_id = _int(request.form.get("product_id"))
    pack_size = (request.form.get("pack_size") or "").strip()
    price, problem = parse_number(request.form.get("selling_price"), "Selling price",
                                  places=PRICE_PLACES, maximum=MAX_PRICE)
    if problem or not product_id or not pack_size:
        flash(problem or "Choose the product and pack size.", "danger")
    else:
        try:
            distributor_stock.set_selling_price(current_user.id, product_id, pack_size, price)
        except CatalogError as exc:
            flash(exc.message, "danger")
        else:
            flash(f"Customers now pay {fmt_money(price)} per {pack_size} pack.", "success")
    return redirect(url_for("orders.distributor_inventory"))


# --- Admin ----------------------------------------------------------------------------------
@orders_bp.route("/admin/orders")
@role_required(ROLE_ADMIN)
def admin_orders():
    order_type = request.args.get("type", "")
    if order_type not in orders.ORDER_PARTIES:
        order_type = ""
    return render_template(
        "orders/admin.html", stats=orders.admin_stats(),
        orders_list=orders.list_orders(order_type=order_type, group=_group(),
                                       q=search_text(request.args)),
        activity=orders.recent_activity(15), dispatches=orders.list_dispatches()[:10],
        group=_group(), groups=orders.STATUS_GROUP_LABELS, order_type=order_type,
        type_labels=orders.ORDER_TYPE_LABELS, q=search_text(request.args),
        status_labels=orders.STATUS_LABELS, dispatch_labels=orders.DISPATCH_LABELS,
    )

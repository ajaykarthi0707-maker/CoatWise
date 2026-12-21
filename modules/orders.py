"""Phase 6 - Order Management and Dispatch Management (services).

Two kinds of order use the same tables:

* DISTRIBUTOR_PURCHASE - a distributor orders from a manufacturer, whose
  finished goods lots (Phase 4) supply it;
* DEALER_PURCHASE - a dealer orders from a distributor, whose own stock
  (modules/distributor_stock.py) supplies it.

Workflow (``orders.status``; every step is written to order_status_history):

    PENDING -> ACCEPTED -> STOCK_RESERVED -> PROCESSING -> READY_FOR_DISPATCH
            -> DISPATCHED -> IN_TRANSIT -> DELIVERED
    (REJECTED by the supplier / CANCELLED by the buyer before dispatch)

Stock rules:

* Free stock = stock on hand - committed stock. In the stock tables
  ``quantity_available`` is the free stock and ``quantity_reserved`` the
  committed stock, so on hand = available + reserved.
* Accepting reserves every line in one transaction (all lines or none), oldest
  stock first. Only stock of a batch whose quality test PASSED is offered or
  reserved (never an untested or failed batch, nor one whose passport was
  revoked), and dispatch and delivery check the quality approval again.
* Rejecting or cancelling releases what was reserved.
* Dispatching deducts the reserved packs (reserved -> dispatched) exactly once:
  every allocation moves from RESERVED to DISPATCHED under a row lock, and a
  repeated request finds nothing left to move.
* Delivery to a distributor adds the packs to its own stock.

Rows are locked in a fixed order (order, then stock rows by id) so two requests
for the same stock wait for each other instead of overselling.
"""
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from database.db import execute, query_all, query_one, transaction
from modules import distributor_stock, inventory
from modules.catalog_common import fmt_money
from modules.notifications import notify
from modules.catalog_common import (
    PRICE_PLACES,
    CatalogError,
    Validator,
    compatible,
    convert,
    like_pattern,
)
from modules.role_management import (
    ROLE_ADMIN,
    ROLE_DEALER,
    ROLE_DISTRIBUTOR,
    ROLE_MANUFACTURER,
    STATUS_APPROVED,
    role_label,
)

DISTRIBUTOR_PURCHASE, DEALER_PURCHASE = "DISTRIBUTOR_PURCHASE", "DEALER_PURCHASE"
# order type -> (buyer role, supplier role)
ORDER_PARTIES = {
    DISTRIBUTOR_PURCHASE: (ROLE_DISTRIBUTOR, ROLE_MANUFACTURER),
    DEALER_PURCHASE: (ROLE_DEALER, ROLE_DISTRIBUTOR),
}
BUYER_ORDER_TYPE = {ROLE_DISTRIBUTOR: DISTRIBUTOR_PURCHASE, ROLE_DEALER: DEALER_PURCHASE}
SUPPLIER_ORDER_TYPE = {ROLE_MANUFACTURER: DISTRIBUTOR_PURCHASE, ROLE_DISTRIBUTOR: DEALER_PURCHASE}
ORDER_TYPE_LABELS = {DISTRIBUTOR_PURCHASE: "Dealer → Manufacturer",
                     DEALER_PURCHASE: "Customer → Dealer"}

(PENDING, ACCEPTED, STOCK_RESERVED, PROCESSING, READY_FOR_DISPATCH, DISPATCHED, IN_TRANSIT,
 DELIVERED, REJECTED, CANCELLED) = (
    "PENDING", "ACCEPTED", "STOCK_RESERVED", "PROCESSING", "READY_FOR_DISPATCH", "DISPATCHED",
    "IN_TRANSIT", "DELIVERED", "REJECTED", "CANCELLED")
WORKFLOW = (PENDING, ACCEPTED, STOCK_RESERVED, PROCESSING, READY_FOR_DISPATCH, DISPATCHED,
            IN_TRANSIT, DELIVERED)
STATUS_LABELS = {
    PENDING: "Order created", ACCEPTED: "Accepted", STOCK_RESERVED: "Stock reserved",
    PROCESSING: "Processing", READY_FOR_DISPATCH: "Ready for dispatch",
    DISPATCHED: "Dispatched", IN_TRANSIT: "In transit", DELIVERED: "Delivered",
    REJECTED: "Rejected", CANCELLED: "Cancelled",
}
CLOSED = (DELIVERED, REJECTED, CANCELLED)
# Buyers may cancel before the supplier starts processing; suppliers may
# reject until the goods leave (reserved stock is released either way).
# The buyer cancels at once only before the supplier confirms; a confirmed order
# that is not yet dispatched needs a cancellation request the supplier approves.
CANCELLABLE = (PENDING,)
CANCEL_REQUESTABLE = (ACCEPTED, STOCK_RESERVED, PROCESSING, READY_FOR_DISPATCH)
CANCEL_REQUEST_LABELS = {"PENDING": "Cancellation requested",
                         "APPROVED": "Cancellation approved",
                         "REJECTED": "Cancellation rejected"}
REJECTABLE = (PENDING, STOCK_RESERVED, PROCESSING, READY_FOR_DISPATCH)
# Filters used by the order lists.
STATUS_GROUPS = {
    "PENDING": (PENDING,),
    "ACTIVE": (ACCEPTED, STOCK_RESERVED, PROCESSING, READY_FOR_DISPATCH, DISPATCHED, IN_TRANSIT),
    "DELIVERED": (DELIVERED,),
    "REJECTED": (REJECTED,),
    "CANCELLED": (CANCELLED,),
}
STATUS_GROUP_LABELS = {"PENDING": "Pending", "ACTIVE": "In progress", "DELIVERED": "Delivered",
                       "REJECTED": "Rejected", "CANCELLED": "Cancelled"}

# What the screens show. The stored workflow keeps its detailed steps; on screen
# they collapse into seven simple statuses.
DISPLAY_STATUS = {
    PENDING: "PENDING", ACCEPTED: "ACCEPTED", STOCK_RESERVED: "ACCEPTED",
    PROCESSING: "PROCESSING", READY_FOR_DISPATCH: "PROCESSING",
    DISPATCHED: "DISPATCHED", IN_TRANSIT: "DISPATCHED", DELIVERED: "DELIVERED",
    REJECTED: "REJECTED", CANCELLED: "CANCELLED",
}
DISPLAY_LABELS = {"PENDING": "Pending", "ACCEPTED": "Accepted", "PROCESSING": "Processing",
                  "DISPATCHED": "Dispatched", "DELIVERED": "Delivered", "REJECTED": "Rejected",
                  "CANCELLED": "Cancelled"}
DISPLAY_GROUPS = {key: tuple(s for s, k in DISPLAY_STATUS.items() if k == key)
                  for key in DISPLAY_LABELS}
# Every status filter a list accepts (the sets agree on their shared keys); customers
# see "Confirmed" for an order that is accepted or being processed.
FILTER_GROUPS = {**STATUS_GROUPS, **DISPLAY_GROUPS,
                 "CONFIRMED": DISPLAY_GROUPS["ACCEPTED"] + DISPLAY_GROUPS["PROCESSING"]}
SIMPLE_STEPS = ("PENDING", "ACCEPTED", "PROCESSING", "DISPATCHED", "DELIVERED")
SIMPLE_STEP_LABELS = {"PENDING": "Order placed", "ACCEPTED": "Accepted",
                      "PROCESSING": "Processing", "DISPATCHED": "Dispatched",
                      "DELIVERED": "Delivered"}

# Dispatch status -> the order status it puts the order in.
DISPATCH_FLOW = ("PENDING", READY_FOR_DISPATCH, DISPATCHED, IN_TRANSIT, DELIVERED)
DISPATCH_LABELS = {"PENDING": "Pending", READY_FOR_DISPATCH: "Ready for dispatch",
                   DISPATCHED: "Dispatched", IN_TRANSIT: "In transit", DELIVERED: "Delivered",
                   "CANCELLED": "Cancelled"}
ORDER_STATUS_FOR_DISPATCH = {"PENDING": PROCESSING, READY_FOR_DISPATCH: READY_FOR_DISPATCH,
                             DISPATCHED: DISPATCHED, IN_TRANSIT: IN_TRANSIT,
                             DELIVERED: DELIVERED}

MAX_LINES = 50
MAX_PACKS_PER_LINE = 100_000
NOTE_MAX = 500
REASON_MAX = 255
ADDRESS_MAX = 500

# Stock from a batch that failed quality control, or whose passport was
# revoked (a recall), is never offered or reserved.
LOT_ELIGIBLE = distributor_stock.sellable("g")
DSTOCK_ELIGIBLE = distributor_stock.sellable("s")


def order_number(supplier_id, seq):
    """Unique order ID, e.g. ORD-007-00012 (supplier 7, its 12th order)."""
    return f"ORD-{supplier_id:03d}-{seq:05d}"


def dispatch_number(supplier_id, seq):
    return f"DSP-{supplier_id:03d}-{seq:05d}"


def pack_price(base_price, product_unit, pack_quantity, pack_unit):
    """Price of one pack from the product's price per unit (20 L at ₹180/L = ₹3,600)."""
    quantity = (convert(pack_quantity, pack_unit, product_unit)
                if compatible(pack_unit, product_unit) else Decimal(pack_quantity))
    return (Decimal(base_price) * quantity).quantize(PRICE_PLACES, rounding=ROUND_HALF_UP)


# --- Suppliers and what they offer ------------------------------------------------------
def _approved_user(user_id, role):
    return query_one(
        "SELECT id, full_name, company_name, email, phone, company_address, role "
        "FROM users WHERE id = %s AND role = %s AND account_status = %s",
        (user_id, role, STATUS_APPROVED),
    )


def offered_items(supplier_id, supplier_role, *, product_id=None, pack_size=None, q=""):
    """Items a supplier can sell now: product + pack size with free stock and price."""
    params = [supplier_id]
    if supplier_role == ROLE_MANUFACTURER:
        sql = (
            "SELECT g.product_id, g.manufacturer_id, p.product_code, p.product_name, p.category, "
            "p.paint_type, p.description, p.unit AS product_unit, p.base_price, g.pack_size, "
            "g.pack_quantity, g.pack_unit, SUM(g.quantity_available) AS free, "
            "u.company_name AS manufacturer_name "
            "FROM finished_goods_inventory g JOIN products p ON p.id = g.product_id "
            "JOIN users u ON u.id = g.manufacturer_id "
            f"WHERE g.manufacturer_id = %s AND p.status = 'ACTIVE' AND {LOT_ELIGIBLE}"
        )
        group = ("GROUP BY g.product_id, g.manufacturer_id, p.product_code, p.product_name, "
                 "p.category, p.paint_type, p.description, p.unit, p.base_price, g.pack_size, "
                 "g.pack_quantity, g.pack_unit, u.company_name")
        prefix = "g"
    else:
        sql = (
            "SELECT s.product_id, s.manufacturer_id, p.product_code, p.product_name, p.category, "
            "p.paint_type, p.description, p.unit AS product_unit, MAX(s.selling_price) AS price, "
            "s.pack_size, s.pack_quantity, s.pack_unit, SUM(s.quantity_available) AS free, "
            "u.company_name AS manufacturer_name "
            "FROM distributor_stock s JOIN products p ON p.id = s.product_id "
            f"JOIN users u ON u.id = s.manufacturer_id WHERE s.distributor_id = %s "
            f"AND {DSTOCK_ELIGIBLE}"
        )
        group = ("GROUP BY s.product_id, s.manufacturer_id, p.product_code, p.product_name, "
                 "p.category, p.paint_type, p.description, p.unit, s.pack_size, s.pack_quantity, "
                 "s.pack_unit, u.company_name")
        prefix = "s"
    if product_id is not None:
        sql += f" AND {prefix}.product_id = %s"
        params.append(product_id)
    if pack_size is not None:
        sql += f" AND {prefix}.pack_size = %s"
        params.append(pack_size)
    if q:
        sql += " AND (p.product_name LIKE %s OR p.product_code LIKE %s OR p.category LIKE %s)"
        params.extend([like_pattern(q)] * 3)
    rows = query_all(f"{sql} {group} HAVING free > 0 "
                     "ORDER BY p.product_name, pack_unit, pack_quantity", params)
    for row in rows:
        row["free"] = int(row["free"])
        if supplier_role == ROLE_MANUFACTURER:
            row["price"] = pack_price(row["base_price"], row["product_unit"],
                                      row["pack_quantity"], row["pack_unit"])
        row["supplier_id"] = supplier_id
    return rows


def suppliers_for(buyer_role):
    """Approved suppliers a buyer can order from, with how many items they offer now."""
    order_type = BUYER_ORDER_TYPE[buyer_role]
    supplier_role = ORDER_PARTIES[order_type][1]
    if supplier_role == ROLE_MANUFACTURER:
        count_sql = (
            "SELECT COUNT(DISTINCT g.product_id, g.pack_size) FROM finished_goods_inventory g "
            "JOIN products p ON p.id = g.product_id WHERE g.manufacturer_id = u.id "
            f"AND g.quantity_available > 0 AND p.status = 'ACTIVE' AND {LOT_ELIGIBLE}")
    else:
        count_sql = ("SELECT COUNT(DISTINCT s.product_id, s.pack_size) FROM distributor_stock s "
                     "WHERE s.distributor_id = u.id AND s.quantity_available > 0 "
                     f"AND {DSTOCK_ELIGIBLE}")
    return query_all(
        f"SELECT u.id, u.company_name, u.full_name, u.phone, u.email, u.company_address, "
        f"({count_sql}) AS items FROM users u WHERE u.role = %s AND u.account_status = %s "
        "ORDER BY u.company_name", (supplier_role, STATUS_APPROVED),
    )


def dealer_catalogue(q="", distributor_id=None, category=""):
    """Everything dealers can order now, across all approved distributors."""
    sql = (
        "SELECT s.distributor_id AS supplier_id, d.company_name AS supplier_name, s.product_id, "
        "p.product_code, p.product_name, p.category, p.paint_type, p.description, "
        "m.company_name AS manufacturer_name, s.pack_size, s.pack_quantity, s.pack_unit, "
        "MAX(s.selling_price) AS price, SUM(s.quantity_available) AS free "
        "FROM distributor_stock s JOIN users d ON d.id = s.distributor_id "
        "JOIN products p ON p.id = s.product_id JOIN users m ON m.id = s.manufacturer_id "
        f"WHERE d.account_status = %s AND d.role = %s AND {DSTOCK_ELIGIBLE}"
    )
    params = [STATUS_APPROVED, ROLE_DISTRIBUTOR]
    if distributor_id:
        sql += " AND s.distributor_id = %s"
        params.append(distributor_id)
    if category:
        sql += " AND p.category = %s"
        params.append(category)
    if q:
        sql += (" AND (p.product_name LIKE %s OR p.product_code LIKE %s OR p.category LIKE %s "
                "OR m.company_name LIKE %s)")
        params.extend([like_pattern(q)] * 4)
    sql += (" GROUP BY s.distributor_id, d.company_name, s.product_id, p.product_code, "
            "p.product_name, p.category, p.paint_type, p.description, m.company_name, "
            "s.pack_size, s.pack_quantity, s.pack_unit HAVING free > 0 "
            "ORDER BY p.product_name, d.company_name, s.pack_unit, s.pack_quantity")
    rows = query_all(sql, params)
    for row in rows:
        row["free"] = int(row["free"])
    return rows


def customer_catalogue(q="", category=""):
    """Browse Products for customers: one row per product (all dealers together)."""
    products = {}
    for row in dealer_catalogue(q, None, category):
        item = products.setdefault(row["product_id"], {
            "product_id": row["product_id"], "product_name": row["product_name"],
            "product_code": row["product_code"], "category": row["category"],
            "dealers": set(), "free": 0, "min_price": row["price"], "max_price": row["price"]})
        item["dealers"].add(row["supplier_name"])
        item["free"] += row["free"]
        item["min_price"] = min(item["min_price"], row["price"])
        item["max_price"] = max(item["max_price"], row["price"])
    for item in products.values():
        item["dealers"] = sorted(item["dealers"])
    return sorted(products.values(), key=lambda p: p["product_name"])


def customer_product(product_id):
    """A product's details and every dealer offer of it (None if not on sale)."""
    product = query_one("SELECT id, product_name, product_code, category, paint_type, description, "
                        "packaging_sizes FROM products WHERE id = %s AND status = 'ACTIVE'",
                        (product_id,))
    if product is None:
        return None
    offers = [row for row in dealer_catalogue() if row["product_id"] == product_id]
    return {**product, "offers": offers, "free": sum(o["free"] for o in offers)}


# --- Placing an order ---------------------------------------------------------------------
def _whole_number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value if value is not None else "").strip()
    return int(text) if text.isdigit() and len(text) < 10 else None


def validate_order(source, lines):
    """Check an order submission. ``lines``: [{"product_id", "pack_size", "quantity"}].

    Lines without a quantity (blank or 0 on the form) are left out. Returns a
    Validator whose data holds supplier_id, items, delivery details and notes.
    """
    v = Validator(source)
    supplier_id = _whole_number(source.get("supplier_id"))
    if not supplier_id:
        v.error("supplier_id", "Choose the supplier to order from.")
    v.data["supplier_id"] = supplier_id

    items, seen = [], set()
    if not isinstance(lines, list):
        lines = []
    for line in lines:
        if not isinstance(line, dict):
            v.error("items", "Each order line needs a product, pack size and quantity.")
            continue
        raw_qty = line.get("quantity")
        if raw_qty in (None, "", 0, "0"):
            continue
        product_id = _whole_number(line.get("product_id"))
        pack_size = str(line.get("pack_size") or "").strip()
        quantity = _whole_number(raw_qty)
        if not product_id or not pack_size:
            v.error("items", "Each order line needs a product and a pack size.")
        elif quantity is None or quantity <= 0:
            v.error("items", "Quantities must be whole numbers of packs above zero.")
        elif quantity > MAX_PACKS_PER_LINE:
            v.error("items", f"At most {MAX_PACKS_PER_LINE:,} packs can be ordered per line.")
        elif (product_id, pack_size) in seen:
            v.error("items", "Each product and pack size can appear only once in an order.")
        else:
            seen.add((product_id, pack_size))
            items.append({"product_id": product_id, "pack_size": pack_size,
                          "quantity": quantity})
    if not items and "items" not in v.errors:
        v.error("items", "Enter the number of packs for at least one product.")
    if len(items) > MAX_LINES:
        v.error("items", f"An order can have at most {MAX_LINES} lines.")
    v.data["items"] = items

    v.text("delivery_address", "Delivery address", ADDRESS_MAX, required=False)
    v.text("notes", "Notes", NOTE_MAX, required=False)
    v.data["requested_delivery_date"] = _date(v, "requested_delivery_date",
                                              "Requested delivery date", not_past=True)
    return v


def _date(v, field, label, not_past=False):
    text = v.raw(field)
    if not text:
        return None
    try:
        value = date.fromisoformat(text)
    except ValueError:
        v.error(field, f"{label} must be a date (YYYY-MM-DD).")
        return None
    if not_past and value < date.today():
        v.error(field, f"{label} cannot be in the past.")
    return value


def place_order(buyer, data):
    """Create a PENDING order. Nothing is reserved until the supplier accepts it.

    Each line must be offered by the supplier now, with enough free stock; the
    price is fixed at this moment.
    """
    order_type = BUYER_ORDER_TYPE.get(buyer["role"])
    if order_type is None:
        raise CatalogError("Only dealers and customers place orders.", http_status=403)
    supplier_role = ORDER_PARTIES[order_type][1]
    supplier = _approved_user(data["supplier_id"], supplier_role)
    if supplier is None:
        raise CatalogError(f"Choose an approved {role_label(supplier_role).lower()} to order from.",
                           field="supplier_id", http_status=400)
    with transaction():
        # Serialise order numbering per supplier.
        query_one("SELECT id FROM users WHERE id = %s FOR UPDATE", (supplier["id"],))
        lines, total = [], Decimal("0")
        for number, item in enumerate(data["items"], start=1):
            offer = offered_items(supplier["id"], supplier_role, product_id=item["product_id"],
                                  pack_size=item["pack_size"])
            if not offer:
                raise CatalogError(
                    f"{supplier['company_name']} has no free stock of the {item['pack_size']} "
                    "pack you chose.", field="items")
            offer = offer[0]
            if item["quantity"] > offer["free"]:
                note = (distributor_stock.held_for_return_note(
                    supplier["id"], item["product_id"], item["pack_size"], offer["free"])
                    if order_type != DISTRIBUTOR_PURCHASE else None)
                raise CatalogError(
                    f"Only {offer['free']} pack(s) of {offer['product_name']} "
                    f"{offer['pack_size']} are available; you ordered {item['quantity']}."
                    + (f" {note}" if note else ""), field="items")
            line_total = (offer["price"] * item["quantity"]).quantize(PRICE_PLACES)
            total += line_total
            lines.append((number, offer, item["quantity"], line_total))
        seq = query_one("SELECT COALESCE(MAX(order_seq), 0) + 1 AS n FROM orders "
                        "WHERE supplier_id = %s", (supplier["id"],))["n"]
        number = order_number(supplier["id"], seq)
        _, order_id = execute(
            "INSERT INTO orders (order_number, order_seq, order_type, buyer_id, supplier_id, "
            "delivery_address, requested_delivery_date, buyer_notes, total_amount, created_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (number, seq, order_type, buyer["id"], supplier["id"],
             data.get("delivery_address") or buyer["company_address"],
             data.get("requested_delivery_date"), data.get("notes"), total, buyer["id"]),
        )
        for line_number, offer, quantity, line_total in lines:
            execute(
                "INSERT INTO order_items (order_id, line_number, manufacturer_id, product_id, "
                "product_code, product_name, pack_size, pack_quantity, pack_unit, quantity, "
                "unit_price, line_total) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (order_id, line_number, offer["manufacturer_id"], offer["product_id"],
                 offer["product_code"], offer["product_name"], offer["pack_size"],
                 offer["pack_quantity"], offer["pack_unit"], quantity, offer["price"],
                 line_total),
            )
        _history(order_id, PENDING, buyer["id"],
                 f"Order placed with {supplier['company_name']}: {len(lines)} line(s)")
    return order_id


# --- Supplier decisions ---------------------------------------------------------------------
def _history(order_id, status, user_id, note=None):
    execute("INSERT INTO order_status_history (order_id, status, note, performed_by) "
            "VALUES (%s, %s, %s, %s)", (order_id, status, (note or None) and note[:NOTE_MAX],
                                         user_id))
    _notify_status(order_id, status, user_id)


# status -> (kind, title, who is told: "buyer", "supplier", "both" or "other")
STATUS_NOTICES = {
    PENDING: ("ORDER_NEW", "New order received", "supplier"),
    ACCEPTED: ("ORDER_CONFIRMED", "Order confirmed", "buyer"),
    REJECTED: ("ORDER_REJECTED", "Order rejected", "buyer"),
    DISPATCHED: ("ORDER_DISPATCHED", "Order dispatched", "buyer"),
    DELIVERED: ("ORDER_DELIVERED", "Order delivered", "both"),
    CANCELLED: ("ORDER_CANCELLED", "Order cancelled", "other"),
}


def _notify_status(order_id, status, user_id):
    """Tell the right party about an order event (same transaction as the event)."""
    if status not in STATUS_NOTICES:
        return
    kind, title, audience = STATUS_NOTICES[status]
    order = query_one(
        "SELECT o.order_number, o.buyer_id, o.supplier_id, o.total_amount, "
        "b.company_name AS buyer_name, s.company_name AS supplier_name FROM orders o "
        "JOIN users b ON b.id = o.buyer_id JOIN users s ON s.id = o.supplier_id "
        "WHERE o.id = %s", (order_id,))
    number, link = order["order_number"], f"/orders/{order['order_number']}"
    if audience in ("supplier", "both") or (audience == "other"
                                            and user_id != order["supplier_id"]):
        notify(order["supplier_id"], kind, title,
               f"{order['buyer_name']}: order {number} ({fmt_money(order['total_amount'])}).",
               link)
    if audience in ("buyer", "both") or (audience == "other" and user_id == order["supplier_id"]):
        notify(order["buyer_id"], kind, title,
               f"{order['supplier_name']}: order {number}.", link)


def _set_status(order, status, user_id, note=None, extra_sql="", extra_params=()):
    execute(f"UPDATE orders SET status = %s{extra_sql} WHERE id = %s",
            (status, *extra_params, order["id"]))
    _history(order["id"], status, user_id, note)
    order["status"] = status


def _lock_order(order_id):
    order = query_one("SELECT * FROM orders WHERE id = %s FOR UPDATE", (order_id,))
    if order is None:
        raise CatalogError("Order not found.", http_status=404)
    return order


def _as_supplier(order, user_id):
    if order["supplier_id"] != user_id:
        raise CatalogError("Order not found.", http_status=404)


def _as_buyer(order, user_id):
    if order["buyer_id"] != user_id:
        raise CatalogError("Order not found.", http_status=404)


def _not_in(order, allowed, action):
    if order["status"] not in allowed:
        raise CatalogError(f"Order {order['order_number']} is "
                           f"{STATUS_LABELS[order['status']].lower()}; it cannot be {action}.")


def _items(order_id):
    return query_all("SELECT * FROM order_items WHERE order_id = %s "
                     "ORDER BY product_id, pack_size", (order_id,))


def _reserve_line(order, item, user_id):
    """Reserve one line, oldest stock first. Raises if free stock is short."""
    reason = f"Order {order['order_number']}"
    if order["order_type"] == DISTRIBUTOR_PURCHASE:
        sources = query_all(
            "SELECT g.* FROM finished_goods_inventory g WHERE g.manufacturer_id = %s "
            f"AND g.product_id = %s AND g.pack_size = %s AND {LOT_ELIGIBLE} "
            "ORDER BY g.id FOR UPDATE",
            (order["supplier_id"], item["product_id"], item["pack_size"]),
        )
        sources = sorted(sources, key=lambda r: (r["manufactured_at"], r["id"]))
    else:
        sources = distributor_stock.lock_rows(order["supplier_id"], item["product_id"],
                                              item["pack_size"])
    free = sum(s["quantity_available"] for s in sources)
    if free < item["quantity"]:
        note = (distributor_stock.held_for_return_note(
            order["supplier_id"], item["product_id"], item["pack_size"], free)
            if order["order_type"] != DISTRIBUTOR_PURCHASE else None)
        raise CatalogError(
            f"Not enough free stock of {item['product_name']} {item['pack_size']}: "
            f"{free} pack(s) free, {item['quantity']} ordered. Nothing was reserved."
            + (f" {note}" if note else ""), field="stock")
    remaining, cost = item["quantity"], Decimal("0")
    for source in sources:
        take = min(remaining, source["quantity_available"])
        if take <= 0:
            continue
        if order["order_type"] != DISTRIBUTOR_PURCHASE:
            cost += Decimal(source["purchase_price"]) * take
        if order["order_type"] == DISTRIBUTOR_PURCHASE:
            inventory.reserve_finished_goods(order["supplier_id"], user_id, source["id"], take,
                                             reason)
            column = "finished_good_id"
        else:
            distributor_stock.reserve(order["supplier_id"], user_id, source["id"], take,
                                      order["id"], reason)
            column = "distributor_stock_id"
        execute(f"INSERT INTO order_allocations (order_id, order_item_id, {column}, quantity) "
                "VALUES (%s, %s, %s, %s)", (order["id"], item["id"], source["id"], take))
        remaining -= take
        if remaining == 0:
            break
    if order["order_type"] != DISTRIBUTOR_PURCHASE:
        # The dealer's purchase cost of these packs, for its profit figures.
        execute("UPDATE order_items SET purchase_cost = %s WHERE id = %s",
                (cost.quantize(PRICE_PLACES, rounding=ROUND_HALF_UP), item["id"]))


def accept_order(supplier_id, user_id, order_id):
    """Accept a pending order and reserve all its stock (all lines or none)."""
    with transaction():
        order = _lock_order(order_id)
        _as_supplier(order, supplier_id)
        if order["status"] != PENDING:
            raise CatalogError(f"Order {order['order_number']} has already been "
                               f"{STATUS_LABELS[order['status']].lower()}; "
                               "only pending orders can be accepted.")
        items = _items(order_id)
        for item in items:
            _reserve_line(order, item, user_id)
        _set_status(order, ACCEPTED, user_id, "Accepted by the supplier",
                    ", accepted_at = NOW()")
        packs = sum(i["quantity"] for i in items)
        _set_status(order, STOCK_RESERVED, user_id, f"{packs} pack(s) reserved from free stock")


def _release(order, user_id, note):
    reason = f"Order {order['order_number']}: {note}"
    allocations = query_all(
        "SELECT * FROM order_allocations WHERE order_id = %s AND status = 'RESERVED' "
        "ORDER BY id FOR UPDATE", (order["id"],))
    for a in allocations:
        if a["finished_good_id"]:
            inventory.release_reservation(order["supplier_id"], user_id, a["finished_good_id"],
                                          a["quantity"], reason)
        else:
            distributor_stock.release(order["supplier_id"], user_id, a["distributor_stock_id"],
                                      a["quantity"], order["id"], reason)
        execute("UPDATE order_allocations SET status = 'RELEASED', released_at = NOW() "
                "WHERE id = %s", (a["id"],))
    execute("UPDATE dispatches SET status = 'CANCELLED' WHERE order_id = %s", (order["id"],))
    return sum(a["quantity"] for a in allocations)


def _close(order, status, user_id, reason):
    released = _release(order, user_id, STATUS_LABELS[status].lower())
    note = reason + (f" ({released} reserved pack(s) released)" if released else "")
    _set_status(order, status, user_id, note, ", closed_reason = %s, closed_at = NOW()",
                (reason[:REASON_MAX],))


def reject_order(supplier_id, user_id, order_id, reason):
    with transaction():
        order = _lock_order(order_id)
        _as_supplier(order, supplier_id)
        _not_in(order, REJECTABLE, "rejected")
        _close(order, REJECTED, user_id, reason)


def cancel_order(buyer_id, user_id, order_id, reason=None):
    with transaction():
        order = _lock_order(order_id)
        _as_buyer(order, buyer_id)
        _not_in(order, CANCELLABLE, "cancelled")
        _close(order, CANCELLED, user_id, reason or "Cancelled by the buyer")


def request_cancellation(buyer_id, user_id, order_id, reason):
    """Ask the supplier to cancel a confirmed order. Nothing changes until approved."""
    reason = (reason or "").strip()
    if not reason:
        raise CatalogError("Please give a reason for the cancellation request.")
    with transaction():
        order = _lock_order(order_id)
        _as_buyer(order, buyer_id)
        if order["status"] not in CANCEL_REQUESTABLE:
            raise CatalogError(f"Order {order['order_number']} is "
                               f"{STATUS_LABELS[order['status']].lower()}; a cancellation "
                               "can be requested only before it is dispatched.")
        if order["cancel_request_status"] in ("PENDING", "REJECTED"):
            raise CatalogError("A cancellation was already requested for this order.")
        execute("UPDATE orders SET cancel_request_status = 'PENDING', "
                "cancel_request_reason = %s, cancel_request_response = NULL, "
                "cancel_requested_at = NOW(), cancel_decided_at = NULL WHERE id = %s",
                (reason[:500], order["id"]))
        notify(order["supplier_id"], "CANCEL_REQUEST", "Cancellation request received",
               f"Order {order['order_number']}: {reason[:200]}",
               f"/orders/{order['order_number']}")


def decide_cancellation(supplier_id, user_id, order_id, approve, response=""):
    """Approve (cancel the order, release its stock) or reject a cancellation request."""
    response = (response or "").strip()
    if not approve and not response:
        raise CatalogError("Please give a reason for rejecting the cancellation.")
    with transaction():
        order = _lock_order(order_id)
        _as_supplier(order, supplier_id)
        if order["cancel_request_status"] != "PENDING":
            raise CatalogError("There is no open cancellation request for this order.")
        if approve:
            if order["status"] not in CANCEL_REQUESTABLE:
                raise CatalogError(f"Order {order['order_number']} is "
                                   f"{STATUS_LABELS[order['status']].lower()}; "
                                   "it can no longer be cancelled.")
            _close(order, CANCELLED, user_id,
                   f"Cancelled on request: {order['cancel_request_reason']}")
            # A paid order: open a refund request for the supplier to process.
            execute("UPDATE payments SET refund_status = 'REQUESTED', refund_reason = %s, "
                    "refund_requested_at = NOW() WHERE order_id = %s AND status = 'PAID' "
                    "AND refund_status IS NULL",
                    (f"Order cancelled: {order['cancel_request_reason']}"[:500], order["id"]))
            execute("UPDATE orders SET payment_status = 'REFUND_REQUESTED' "
                    "WHERE id = %s AND payment_status = 'PAID'", (order["id"],))
        execute("UPDATE orders SET cancel_request_status = %s, cancel_request_response = %s, "
                "cancel_decided_at = NOW() WHERE id = %s",
                ("APPROVED" if approve else "REJECTED", response[:500] or None, order["id"]))
        if not approve:
            notify(order["buyer_id"], "CANCEL_DECISION", "Cancellation request rejected",
                   f"Order {order['order_number']}: {response[:200]}",
                   f"/orders/{order['order_number']}")


def start_processing(supplier_id, user_id, order_id):
    with transaction():
        order = _lock_order(order_id)
        _as_supplier(order, supplier_id)
        _not_in(order, (STOCK_RESERVED,), "moved to processing")
        _set_status(order, PROCESSING, user_id, "Order is being prepared")


# --- Dispatch -------------------------------------------------------------------------------------
def validate_dispatch(source):
    """Transport details. All optional here; dispatching itself needs the
    transporter and the dispatch date (see :func:`update_dispatch`)."""
    v = Validator(source)
    v.text("transporter_name", "Transporter", 150, required=False)
    contact = v.text("transporter_contact", "Transporter contact", 30, required=False)
    if contact and not all(c.isdigit() or c in "+- ()" for c in contact):
        v.error("transporter_contact", "Transporter contact may use digits, spaces, +, - and ().")
    vehicle = v.text("vehicle_number", "Vehicle number", 30, required=False)
    v.data["vehicle_number"] = vehicle.upper() if vehicle else None
    v.text("tracking_number", "Tracking number", 60, required=False)
    v.text("notes", "Dispatch notes", NOTE_MAX, required=False)
    v.data["dispatch_date"] = _date(v, "dispatch_date", "Dispatch date")
    v.data["expected_delivery_date"] = _date(v, "expected_delivery_date",
                                             "Expected delivery date")
    status = v.raw("status").upper()
    if status and status not in DISPATCH_FLOW:
        v.error("status", "Choose a valid dispatch status.")
    v.data["status"] = status or None
    if (v.data["dispatch_date"] and v.data["expected_delivery_date"]
            and v.data["expected_delivery_date"] < v.data["dispatch_date"]):
        v.error("expected_delivery_date", "Expected delivery cannot be before the dispatch date.")
    return v


DISPATCH_FIELDS = ("transporter_name", "transporter_contact", "vehicle_number",
                   "tracking_number", "dispatch_date", "expected_delivery_date", "notes")


def create_dispatch(supplier_id, user_id, order_id, data):
    """Open the dispatch record of an order whose stock is reserved."""
    with transaction():
        order = _lock_order(order_id)
        _as_supplier(order, supplier_id)
        if query_one("SELECT id FROM dispatches WHERE order_id = %s", (order_id,)):
            raise CatalogError(f"Order {order['order_number']} already has a dispatch record.")
        _not_in(order, (STOCK_RESERVED, PROCESSING), "dispatched yet")
        query_one("SELECT id FROM users WHERE id = %s FOR UPDATE", (supplier_id,))
        seq = query_one("SELECT COALESCE(MAX(dispatch_seq), 0) + 1 AS n FROM dispatches "
                        "WHERE supplier_id = %s", (supplier_id,))["n"]
        number = dispatch_number(supplier_id, seq)
        values = [data.get(f) for f in DISPATCH_FIELDS]
        _, dispatch_id = execute(
            "INSERT INTO dispatches (dispatch_number, dispatch_seq, order_id, supplier_id, "
            f"{', '.join(DISPATCH_FIELDS)}, created_by) VALUES (%s, %s, %s, %s, "
            f"{', '.join(['%s'] * len(DISPATCH_FIELDS))}, %s)",
            (number, seq, order_id, supplier_id, *values, user_id),
        )
        for item in _items(order_id):
            execute("INSERT INTO dispatch_items (dispatch_id, order_item_id, quantity) "
                    "VALUES (%s, %s, %s)", (dispatch_id, item["id"], item["quantity"]))
        if order["status"] == STOCK_RESERVED:
            _set_status(order, PROCESSING, user_id, f"Dispatch {number} created")
        else:
            _history(order_id, PROCESSING, user_id, f"Dispatch {number} created")
        target = data.get("status")
        if target and target != "PENDING":
            _advance(order, _lock_dispatch(order_id), target, user_id, {})
    return dispatch_id


def _lock_dispatch(order_id):
    return query_one("SELECT * FROM dispatches WHERE order_id = %s FOR UPDATE", (order_id,))


def _require_quality_approved(order, allocation_status, action):
    """Refuse to ``action`` stock of a batch that has not PASSED quality testing."""
    rows = query_all(
        "SELECT DISTINCT b.batch_code FROM order_allocations a "
        "LEFT JOIN finished_goods_inventory g ON g.id = a.finished_good_id "
        "LEFT JOIN distributor_stock s ON s.id = a.distributor_stock_id "
        "JOIN production_batches b ON b.id = COALESCE(g.batch_id, s.batch_id) "
        "WHERE a.order_id = %s AND a.status = %s AND NOT EXISTS (SELECT 1 FROM quality_tests qt "
        "WHERE qt.batch_id = b.id AND qt.status = 'PASSED')", (order["id"], allocation_status))
    if rows:
        raise CatalogError(
            f"This order cannot be {action}: batch "
            f"{', '.join(r['batch_code'] for r in rows)} has not passed quality testing. "
            "Only quality-approved paint can reach dealers and customers.")


def _ship(order, user_id):
    """Deduct every reserved pack of the order (reserved -> dispatched), once."""
    reason = f"Order {order['order_number']} dispatched"
    allocations = query_all(
        "SELECT * FROM order_allocations WHERE order_id = %s AND status = 'RESERVED' "
        "ORDER BY id FOR UPDATE", (order["id"],))
    if not allocations:
        raise CatalogError("This order has no reserved stock left to dispatch.")
    expired = query_all(
        "SELECT DISTINCT b.batch_code FROM order_allocations a "
        "LEFT JOIN finished_goods_inventory g ON g.id = a.finished_good_id "
        "LEFT JOIN distributor_stock s ON s.id = a.distributor_stock_id "
        "JOIN production_batches b ON b.id = COALESCE(g.batch_id, s.batch_id) "
        "WHERE a.order_id = %s AND a.status = 'RESERVED' AND b.expiry_date < CURDATE()",
        (order["id"],))
    _require_quality_approved(order, "RESERVED", "dispatched")
    if expired:
        raise CatalogError("Expired stock cannot be dispatched: batch "
                           f"{', '.join(r['batch_code'] for r in expired)} has passed its "
                           "expiry date. Reject the order or ask the buyer to cancel it.")
    for a in allocations:
        if a["finished_good_id"]:
            inventory.dispatch_finished_goods(order["supplier_id"], user_id,
                                              a["finished_good_id"], a["quantity"], reason)
        else:
            distributor_stock.dispatch(order["supplier_id"], user_id, a["distributor_stock_id"],
                                       a["quantity"], order["id"], reason)
        execute("UPDATE order_allocations SET status = 'DISPATCHED', dispatched_at = NOW() "
                "WHERE id = %s", (a["id"],))


def _deliver(order, user_id):
    """Delivered to a distributor: the packs become its own stock."""
    if order["order_type"] != DISTRIBUTOR_PURCHASE:
        return
    rows = query_all(
        "SELECT a.quantity, a.finished_good_id, i.unit_price FROM order_allocations a "
        "JOIN order_items i ON i.id = a.order_item_id "
        "WHERE a.order_id = %s AND a.status = 'DISPATCHED' ORDER BY a.id", (order["id"],))
    for row in rows:
        lot = query_one("SELECT * FROM finished_goods_inventory WHERE id = %s",
                        (row["finished_good_id"],))
        distributor_stock.receive(order["buyer_id"], user_id, lot, row["quantity"],
                                  row["unit_price"], order["id"],
                                  f"Order {order['order_number']} delivered")


def _advance(order, dispatch, target, user_id, data):
    """Move the dispatch (and order) forward to ``target``, step by step."""
    current = DISPATCH_FLOW.index(dispatch["status"])
    goal = DISPATCH_FLOW.index(target)
    if goal <= current:
        raise CatalogError(f"Dispatch {dispatch['dispatch_number']} is already "
                           f"{DISPATCH_LABELS[dispatch['status']].lower()}; "
                           "its status can only move forward.")
    details = {f: data.get(f) or dispatch[f] for f in DISPATCH_FIELDS}
    steps = DISPATCH_FLOW[current + 1:goal + 1]
    if DISPATCHED in steps:
        details["dispatch_date"] = details["dispatch_date"] or date.today()
        if not details["transporter_name"]:
            raise CatalogError("Enter the transporter before dispatching.",
                               field="transporter_name", http_status=400)
    if (details["dispatch_date"] and details["expected_delivery_date"]
            and details["expected_delivery_date"] < details["dispatch_date"]):
        raise CatalogError("Expected delivery cannot be before the dispatch date.",
                           field="expected_delivery_date", http_status=400)
    for step in steps:
        note = None
        if step == DISPATCHED:
            _ship(order, user_id)
            note = (f"Dispatch {dispatch['dispatch_number']} left with "
                    f"{details['transporter_name']}")
        elif step == IN_TRANSIT and details["tracking_number"]:
            note = f"Tracking number {details['tracking_number']}"
        elif step == DELIVERED:
            _require_quality_approved(order, "DISPATCHED", "delivered")
            _deliver(order, user_id)
        extra = ", delivered_at = NOW()" if step == DELIVERED else ""
        _set_status(order, ORDER_STATUS_FOR_DISPATCH[step], user_id, note, extra)
        if step == DELIVERED:
            # Dealer Payment Tracking: a delivered dealer order becomes an invoice to collect.
            from modules import receivables

            receivables.create_for_order(order, user_id)
    execute(
        "UPDATE dispatches SET status = %s, "
        f"{', '.join(f + ' = %s' for f in DISPATCH_FIELDS)}, "
        "dispatched_at = COALESCE(dispatched_at, IF(%s, NOW(), NULL)), "
        "delivered_at = IF(%s, NOW(), delivered_at) WHERE id = %s",
        (target, *[details[f] for f in DISPATCH_FIELDS],
         DISPATCHED in steps, target == DELIVERED, dispatch["id"]),
    )


def update_dispatch(supplier_id, user_id, order_id, data):
    """Change transport details and/or move the dispatch status forward.

    Asking for the status it already has only saves the details, so a repeated
    "Dispatched" request never deducts stock a second time.
    """
    with transaction():
        order = _lock_order(order_id)
        _as_supplier(order, supplier_id)
        dispatch = _lock_dispatch(order_id)
        if dispatch is None:
            raise CatalogError("Create the dispatch record first.")
        if dispatch["status"] in (DELIVERED, "CANCELLED"):
            raise CatalogError(f"Dispatch {dispatch['dispatch_number']} is "
                               f"{DISPATCH_LABELS[dispatch['status']].lower()} and can no "
                               "longer be changed.")
        target = data.get("status")
        if target and target != dispatch["status"]:
            _advance(order, dispatch, target, user_id, data)
        else:
            details = {f: data.get(f) or dispatch[f] for f in DISPATCH_FIELDS}
            if (details["dispatch_date"] and details["expected_delivery_date"]
                    and details["expected_delivery_date"] < details["dispatch_date"]):
                raise CatalogError("Expected delivery cannot be before the dispatch date.",
                                   field="expected_delivery_date", http_status=400)
            execute(f"UPDATE dispatches SET {', '.join(f + ' = %s' for f in DISPATCH_FIELDS)} "
                    "WHERE id = %s", (*[details[f] for f in DISPATCH_FIELDS], dispatch["id"]))


def confirm_delivery(buyer_id, user_id, order_id):
    """The buyer confirms the goods arrived."""
    with transaction():
        order = _lock_order(order_id)
        _as_buyer(order, buyer_id)
        _not_in(order, (DISPATCHED, IN_TRANSIT), "confirmed as delivered")
        _advance(order, _lock_dispatch(order_id), DELIVERED, user_id, {})


# --- Reading orders -----------------------------------------------------------------------------
ORDER_SELECT = (
    "SELECT o.*, b.company_name AS buyer_name, b.full_name AS buyer_contact, "
    "b.phone AS buyer_phone, b.email AS buyer_email, b.role AS buyer_role, "
    "s.company_name AS supplier_name, s.full_name AS supplier_contact, "
    "s.phone AS supplier_phone, s.email AS supplier_email, "
    "s.company_address AS supplier_address, s.role AS supplier_role, "
    "d.dispatch_number, d.status AS dispatch_status, d.expected_delivery_date, "
    "d.dispatch_date, d.transporter_name, d.tracking_number, "
    "(SELECT COUNT(*) FROM order_items i WHERE i.order_id = o.id) AS line_count, "
    "(SELECT SUM(i.quantity) FROM order_items i WHERE i.order_id = o.id) AS pack_count, "
    "(SELECT GROUP_CONCAT(CONCAT(i.product_name, ' ', i.pack_size, ' × ', i.quantity) "
    "  ORDER BY i.line_number SEPARATOR '; ') FROM order_items i "
    "  WHERE i.order_id = o.id) AS item_summary "
    "FROM orders o JOIN users b ON b.id = o.buyer_id JOIN users s ON s.id = o.supplier_id "
    "LEFT JOIN dispatches d ON d.order_id = o.id"
)


def list_orders(*, buyer_id=None, supplier_id=None, order_type=None, group="", q="",
                limit=500):
    where, params = [], []
    if buyer_id is not None:
        where.append("o.buyer_id = %s")
        params.append(buyer_id)
    if supplier_id is not None:
        where.append("o.supplier_id = %s")
        params.append(supplier_id)
    if order_type in ORDER_PARTIES:
        where.append("o.order_type = %s")
        params.append(order_type)
    if group in FILTER_GROUPS:
        statuses = FILTER_GROUPS[group]
        where.append(f"o.status IN ({', '.join(['%s'] * len(statuses))})")
        params.extend(statuses)
    if q:
        where.append("(o.order_number LIKE %s OR d.dispatch_number LIKE %s OR b.company_name "
                     "LIKE %s OR s.company_name LIKE %s OR EXISTS (SELECT 1 FROM order_items i "
                     "WHERE i.order_id = o.id AND (i.product_name LIKE %s OR i.product_code "
                     "LIKE %s)))")
        params.extend([like_pattern(q)] * 6)
    sql = ORDER_SELECT + (" WHERE " + " AND ".join(where) if where else "")
    rows = query_all(sql + " ORDER BY o.created_at DESC, o.id DESC LIMIT %s", (*params, limit))
    for row in rows:
        row["pack_count"] = int(row["pack_count"] or 0)
    return rows


def get_order(order_id=None, number=None):
    if number is not None:
        row = query_one(ORDER_SELECT + " WHERE o.order_number = %s", (number,))
    else:
        row = query_one(ORDER_SELECT + " WHERE o.id = %s", (order_id,))
    if row:
        row["pack_count"] = int(row["pack_count"] or 0)
    return row


def can_view(order, user):
    return user.role == ROLE_ADMIN or user.id in (order["buyer_id"], order["supplier_id"])


def order_items(order_id):
    return query_all("SELECT * FROM order_items WHERE order_id = %s ORDER BY line_number",
                     (order_id,))


def allocations(order_id):
    """Reserved/dispatched stock of an order with its production batch and passport."""
    return query_all(
        "SELECT a.*, i.product_name, i.pack_size, b.batch_code, b.id AS batch_id, "
        "(SELECT p.passport_code FROM digital_product_passports p WHERE p.batch_id = b.id "
        " AND p.status = 'ACTIVE' LIMIT 1) AS passport_code "
        "FROM order_allocations a JOIN order_items i ON i.id = a.order_item_id "
        "LEFT JOIN finished_goods_inventory g ON g.id = a.finished_good_id "
        "LEFT JOIN distributor_stock s ON s.id = a.distributor_stock_id "
        "JOIN production_batches b ON b.id = COALESCE(g.batch_id, s.batch_id) "
        "WHERE a.order_id = %s ORDER BY i.line_number, a.id", (order_id,))


def history(order_id):
    return query_all(
        "SELECT h.*, u.full_name AS performed_by_name, u.company_name AS performed_by_company "
        "FROM order_status_history h LEFT JOIN users u ON u.id = h.performed_by "
        "WHERE h.order_id = %s ORDER BY h.created_at, h.id", (order_id,))


def dispatch_for(order_id):
    return query_one("SELECT * FROM dispatches WHERE order_id = %s", (order_id,))


def tracking_steps(order, events):
    """The eight workflow steps with when each was reached (for the timeline)."""
    reached = {}
    for event in events:
        reached.setdefault(event["status"], event["created_at"])
    position = WORKFLOW.index(order["status"]) if order["status"] in WORKFLOW else -1
    steps = []
    for index, status in enumerate(WORKFLOW):
        steps.append({"status": status, "label": STATUS_LABELS[status],
                      "at": reached.get(status),
                      "state": ("done" if index < position or order["status"] == DELIVERED
                                else "current" if index == position else "todo")})
    return steps


def simple_steps(order, events):
    """The five on-screen steps (Order placed ... Delivered) and when each was reached."""
    reached = {}
    for event in events:
        reached.setdefault(DISPLAY_STATUS.get(event["status"]), event["created_at"])
    current = DISPLAY_STATUS[order["status"]]
    position = SIMPLE_STEPS.index(current) if current in SIMPLE_STEPS else None
    steps = []
    for index, key in enumerate(SIMPLE_STEPS):
        if position is None:  # rejected or cancelled: show only what was reached
            state = "done" if key in reached else "todo"
        elif index < position or current == "DELIVERED":
            state = "done"
        else:
            state = "current" if index == position else "todo"
        steps.append({"status": key, "label": SIMPLE_STEP_LABELS[key],
                      "at": reached.get(key), "state": state})
    return steps


def list_dispatches(supplier_id=None, status="", q=""):
    sql = ("SELECT d.*, o.order_number, o.status AS order_status, o.order_type, "
           "b.company_name AS buyer_name, "
           "(SELECT SUM(x.quantity) FROM dispatch_items x WHERE x.dispatch_id = d.id) AS packs "
           "FROM dispatches d JOIN orders o ON o.id = d.order_id JOIN users b ON b.id = o.buyer_id")
    where, params = [], []
    if supplier_id is not None:
        where.append("d.supplier_id = %s")
        params.append(supplier_id)
    if status in DISPATCH_LABELS:
        where.append("d.status = %s")
        params.append(status)
    if q:
        where.append("(d.dispatch_number LIKE %s OR o.order_number LIKE %s OR b.company_name "
                     "LIKE %s OR d.tracking_number LIKE %s OR d.transporter_name LIKE %s)")
        params.extend([like_pattern(q)] * 5)
    if where:
        sql += " WHERE " + " AND ".join(where)
    rows = query_all(sql + " ORDER BY d.created_at DESC, d.id DESC", params)
    for row in rows:
        row["packs"] = int(row["packs"] or 0)
    return rows


def incoming_shipments(buyer_id):
    """Orders on their way to a buyer (dispatched or in transit)."""
    return [o for o in list_orders(buyer_id=buyer_id, group="ACTIVE")
            if o["status"] in (DISPATCHED, IN_TRANSIT)]


# --- Customers ------------------------------------------------------------------------------
# A customer sees four tracking steps: Pending -> Confirmed -> Dispatched -> Delivered.
CUSTOMER_STATUS = {**DISPLAY_STATUS, ACCEPTED: "CONFIRMED", STOCK_RESERVED: "CONFIRMED",
                   PROCESSING: "CONFIRMED", READY_FOR_DISPATCH: "CONFIRMED"}
CUSTOMER_LABELS = {"PENDING": "Pending", "CONFIRMED": "Confirmed", "DISPATCHED": "Dispatched",
                   "DELIVERED": "Delivered", "REJECTED": "Rejected", "CANCELLED": "Cancelled"}
CUSTOMER_STEPS = ("PENDING", "CONFIRMED", "DISPATCHED", "DELIVERED")
# The order events a customer is told about.
def customer_steps(order, events):
    """The four customer tracking steps and when each was reached."""
    reached = {}
    for event in events:
        reached.setdefault(CUSTOMER_STATUS.get(event["status"]), event["created_at"])
    current = CUSTOMER_STATUS[order["status"]]
    position = CUSTOMER_STEPS.index(current) if current in CUSTOMER_STEPS else None
    steps = []
    for index, key in enumerate(CUSTOMER_STEPS):
        if position is None:
            state = "done" if key in reached else "todo"
        elif index < position or current == "DELIVERED":
            state = "done"
        else:
            state = "current" if index == position else "todo"
        steps.append({"status": key, "label": CUSTOMER_LABELS[key], "at": reached.get(key),
                      "state": state})
    return steps


def dealer_customers(dealer_id):
    """Customers who ordered from a dealer: orders, purchase value and last order date.
    The value leaves out rejected and cancelled orders."""
    return query_all(
        "SELECT b.id, b.full_name, b.company_name, COUNT(*) AS orders, "
        "COALESCE(SUM(CASE WHEN o.status NOT IN ('REJECTED', 'CANCELLED') "
        "THEN o.total_amount END), 0) AS purchase_value, MAX(o.created_at) AS last_order "
        "FROM orders o JOIN users b ON b.id = o.buyer_id "
        "WHERE o.supplier_id = %s AND o.order_type = %s "
        "GROUP BY b.id, b.full_name, b.company_name ORDER BY last_order DESC",
        (dealer_id, DEALER_PURCHASE))


def reorder_lines(order):
    """The lines of an earlier order with what the dealer can supply now."""
    lines = []
    for item in order_items(order["id"]):
        offer = offered_items(order["supplier_id"], ORDER_PARTIES[order["order_type"]][1],
                              product_id=item["product_id"], pack_size=item["pack_size"])
        free = offer[0]["free"] if offer else 0
        lines.append({"product_id": item["product_id"], "product_name": item["product_name"],
                      "pack_size": item["pack_size"], "quantity": item["quantity"],
                      "free": free, "available": free >= item["quantity"]})
    return lines


# --- Statistics -------------------------------------------------------------------------------
def _counts(column, user_id):
    rows = query_all(f"SELECT status, COUNT(*) AS n FROM orders WHERE {column} = %s "
                     "GROUP BY status", (user_id,))
    return {r["status"]: r["n"] for r in rows}


def summarize(by_status):
    total = sum(by_status.values())
    grouped = {g: sum(by_status.get(s, 0) for s in statuses)
               for g, statuses in FILTER_GROUPS.items()}
    return {"total": total, "by_status": {s: by_status.get(s, 0) for s in STATUS_LABELS},
            **{g.lower(): n for g, n in grouped.items()}}


def stats_as_supplier(user_id):
    return summarize(_counts("supplier_id", user_id))


def stats_as_buyer(user_id):
    return summarize(_counts("buyer_id", user_id))


def admin_stats():
    rows = query_all("SELECT status, COUNT(*) AS n FROM orders GROUP BY status")
    result = summarize({r["status"]: r["n"] for r in rows})
    result["by_type"] = {t: query_one("SELECT COUNT(*) AS n FROM orders WHERE order_type = %s",
                                      (t,))["n"] for t in ORDER_PARTIES}
    value = query_one("SELECT COALESCE(SUM(total_amount), 0) AS v FROM orders "
                      "WHERE status NOT IN ('REJECTED', 'CANCELLED')")["v"]
    result["order_value"] = Decimal(value)
    result["dispatches"] = query_one("SELECT COUNT(*) AS n FROM dispatches")["n"]
    return result


def recent_activity(limit=12, user_id=None):
    """Latest order events (Admin: everyone; otherwise orders of ``user_id``)."""
    sql = ("SELECT h.status, h.note, h.created_at, o.order_number, o.order_type, "
           "u.full_name AS performed_by_name, u.company_name AS performed_by_company "
           "FROM order_status_history h JOIN orders o ON o.id = h.order_id "
           "LEFT JOIN users u ON u.id = h.performed_by")
    params = []
    if user_id is not None:
        sql += " WHERE o.buyer_id = %s OR o.supplier_id = %s"
        params = [user_id, user_id]
    return query_all(sql + " ORDER BY h.created_at DESC, h.id DESC LIMIT %s", (*params, limit))


def now_text():
    return datetime.now().strftime("%d %b %Y, %H:%M")

"""Phase 6 - a distributor's own stock of finished paint.

Packs a distributor receives from a manufacturer order become rows of
``distributor_stock``, one per manufacturer lot, so the production batch (and
its Digital Product Passport) stays traceable down to the dealer.

Each row keeps ``received = available + reserved + dispatched`` (a CHECK
constraint enforces it):

* available - free stock, which dealers can order;
* reserved  - committed to accepted dealer orders that have not left yet;
* dispatched - packs that have left the warehouse.

Every change is written to ``distributor_stock_movements`` with the balance of
free stock after it. An order can move a row only once per movement type (a
unique key), so a repeated request can never reserve, release, dispatch or
receive the same packs twice.
"""
from decimal import ROUND_HALF_UP, Decimal

from database.db import execute, query_all, query_one, transaction
from modules.catalog_common import (PRICE_PLACES, CatalogError, fmt_money, like_pattern,
                                    round_quantity)

def sellable(alias):
    """SQL condition: the stock row ``alias`` comes from a batch that may be sold -
    one whose quality test PASSED (never an untested, still-testing or failed
    batch), and not one whose passport was revoked (a recall). Used for
    manufacturer lots and distributor stock alike."""
    return (f"EXISTS (SELECT 1 FROM quality_tests qt WHERE qt.batch_id = {alias}.batch_id "
            "AND qt.status = 'PASSED') AND NOT EXISTS (SELECT 1 FROM digital_product_passports "
            f"dp WHERE dp.batch_id = {alias}.batch_id AND dp.status = 'REVOKED') "
            # Batch expiry: an expired batch is never offered, reserved or sold.
            "AND NOT EXISTS (SELECT 1 FROM production_batches xb "
            f"WHERE xb.id = {alias}.batch_id AND xb.expiry_date < CURDATE())")


RECEIPT, RESERVATION, RESERVATION_RELEASE, DISPATCH, RETURN = (
    "RECEIPT", "RESERVATION", "RESERVATION_RELEASE", "DISPATCH", "RETURN")

# movement type -> (label, Bootstrap icon)
MOVEMENT_TYPES = {
    RECEIPT: ("Received from manufacturer", "box-arrow-in-down"),
    RESERVATION: ("Reserved for customer order", "lock"),
    RESERVATION_RELEASE: ("Reservation released", "unlock"),
    DISPATCH: ("Dispatched to customer", "truck"),
    RETURN: ("Return (customer or to manufacturer)", "arrow-return-left"),
}
REASON_MAX = 255


def _record(distributor_id, user_id, stock_id, movement_type, change, balance, order_id, reason,
            return_request_id=None):
    execute(
        "INSERT INTO distributor_stock_movements (distributor_id, stock_id, movement_type, "
        "quantity_change, balance_after, order_id, return_request_id, reason, performed_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (distributor_id, stock_id, movement_type, change, balance, order_id, return_request_id,
         (reason or None) and reason[:REASON_MAX], user_id),
    )


def return_held(distributor_id, product_id=None, pack_size=None, stock_id=None):
    """Packs held out of free stock for the dealer's open (pending or approved)
    returns to the manufacturer: they cannot be sold, reserved or dispatched."""
    sql = ("SELECT COALESCE(-SUM(m.quantity_change), 0) AS n FROM distributor_stock_movements m "
           "JOIN return_requests r ON r.id = m.return_request_id "
           "JOIN distributor_stock s ON s.id = m.stock_id "
           "WHERE m.distributor_id = %s AND r.status IN ('PENDING', 'APPROVED')")
    params = [distributor_id]
    for column, value in (("s.product_id", product_id), ("s.pack_size", pack_size),
                          ("s.id", stock_id)):
        if value is not None:
            sql += f" AND {column} = %s"
            params.append(value)
    return max(int(query_one(sql, params)["n"]), 0)


def held_for_return_note(distributor_id, product_id, pack_size, free):
    """The message a customer order gets when free stock is short because of a
    return hold, or None."""
    held = return_held(distributor_id, product_id, pack_size)
    if not held:
        return None
    def buckets(n):
        return f"{n} bucket" + ("" if n == 1 else "s")
    return (f"Only {buckets(free)} {'is' if free == 1 else 'are'} available for sale. "
            f"The remaining {buckets(held)} {'is' if held == 1 else 'are'} reserved for a "
            "manufacturer return.")


def lock_rows(distributor_id, product_id, pack_size):
    """Lock the distributor's sellable stock rows of one product and pack size
    (in id order, so concurrent orders cannot deadlock); oldest stock first."""
    rows = query_all(
        "SELECT * FROM distributor_stock s WHERE s.distributor_id = %s AND s.product_id = %s "
        f"AND s.pack_size = %s AND {sellable('s')} ORDER BY s.id FOR UPDATE",
        (distributor_id, product_id, pack_size),
    )
    return sorted(rows, key=lambda r: (r["first_received_at"], r["id"]))


def _move(distributor_id, user_id, stock_id, packs, movement_type, column_from, column_to,
          order_id, reason):
    with transaction():
        row = query_one(
            "SELECT * FROM distributor_stock WHERE id = %s AND distributor_id = %s FOR UPDATE",
            (stock_id, distributor_id),
        )
        if row is None:
            raise CatalogError("Stock item not found.", http_status=404)
        if packs <= 0 or packs > row[column_from]:
            raise CatalogError(
                f"Only {row[column_from]} pack(s) of {row['pack_size']} are "
                f"{column_from.replace('quantity_', '')}.", field="stock")
        execute(
            f"UPDATE distributor_stock SET {column_from} = {column_from} - %s, "
            f"{column_to} = {column_to} + %s WHERE id = %s AND {column_from} >= %s",
            (packs, packs, stock_id, packs),
        )
        available = row["quantity_available"] + (
            packs if column_to == "quantity_available" else
            -packs if column_from == "quantity_available" else 0)
        _record(distributor_id, user_id, stock_id, movement_type,
                packs if column_to == "quantity_available" else -packs,
                available, order_id, reason)


def reserve(distributor_id, user_id, stock_id, packs, order_id, reason=None):
    """Free -> committed, for an accepted dealer order."""
    _move(distributor_id, user_id, stock_id, packs, RESERVATION,
          "quantity_available", "quantity_reserved", order_id, reason)


def release(distributor_id, user_id, stock_id, packs, order_id, reason=None):
    """Committed -> free, when a dealer order is rejected or cancelled."""
    _move(distributor_id, user_id, stock_id, packs, RESERVATION_RELEASE,
          "quantity_reserved", "quantity_available", order_id, reason)


def dispatch(distributor_id, user_id, stock_id, packs, order_id, reason=None):
    """Committed -> dispatched: the packs leave the distributor's warehouse."""
    _move(distributor_id, user_id, stock_id, packs, DISPATCH,
          "quantity_reserved", "quantity_dispatched", order_id, reason)


def receive(distributor_id, user_id, lot, packs, unit_price, order_id, reason=None):
    """Add packs of a manufacturer lot that were delivered to the distributor.

    A new item is offered to dealers at the price the distributor already
    charges for that product and pack size, or else at its purchase price; the
    distributor can change it on the Inventory page.
    """
    with transaction():
        row = query_one(
            "SELECT * FROM distributor_stock WHERE distributor_id = %s AND finished_good_id = %s "
            "FOR UPDATE", (distributor_id, lot["id"]),
        )
        if row:
            execute(
                "UPDATE distributor_stock SET quantity_received = quantity_received + %s, "
                "quantity_available = quantity_available + %s, purchase_price = %s WHERE id = %s",
                (packs, packs, unit_price, row["id"]),
            )
            stock_id, balance = row["id"], row["quantity_available"] + packs
        else:
            current = query_one(
                "SELECT selling_price FROM distributor_stock WHERE distributor_id = %s "
                "AND product_id = %s AND pack_size = %s ORDER BY id DESC LIMIT 1",
                (distributor_id, lot["product_id"], lot["pack_size"]),
            )
            _, stock_id = execute(
                "INSERT INTO distributor_stock (distributor_id, finished_good_id, manufacturer_id, "
                "product_id, batch_id, pack_size, pack_quantity, pack_unit, quantity_received, "
                "quantity_available, purchase_price, selling_price, first_received_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())",
                (distributor_id, lot["id"], lot["manufacturer_id"], lot["product_id"],
                 lot["batch_id"], lot["pack_size"], lot["pack_quantity"], lot["pack_unit"],
                 packs, packs, unit_price,
                 current["selling_price"] if current else unit_price),
            )
            balance = packs
        _record(distributor_id, user_id, stock_id, RECEIPT, packs, balance, order_id, reason)
    return stock_id


def set_selling_price(distributor_id, product_id, pack_size, price):
    """Set the price customers pay the dealer for one product and pack size (all its
    lots). It must be higher than what the dealer paid the manufacturer (the
    highest purchase price of those lots). Orders already placed keep their price."""
    price = Decimal(price).quantize(PRICE_PLACES, rounding=ROUND_HALF_UP)
    found = query_one(
        "SELECT COUNT(*) AS n, MAX(purchase_price) AS purchase FROM distributor_stock "
        "WHERE distributor_id = %s AND product_id = %s AND pack_size = %s",
        (distributor_id, product_id, pack_size),
    )
    if not found["n"]:
        raise CatalogError("You do not stock this product and pack size.", http_status=404)
    purchase = Decimal(found["purchase"])
    if price <= purchase:
        raise CatalogError(
            f"The selling price must be higher than your purchase price of {fmt_money(purchase)} "
            f"per {pack_size} pack. Enter more than {fmt_money(purchase)}.",
            field="selling_price", http_status=400)
    execute(
        "UPDATE distributor_stock SET selling_price = %s WHERE distributor_id = %s "
        "AND product_id = %s AND pack_size = %s", (price, distributor_id, product_id, pack_size),
    )
    return price


# --- Queries ---------------------------------------------------------------------------
def summary(distributor_id, q=""):
    """Stock per product and pack size. On hand = free + committed."""
    sql = (
        "SELECT s.product_id, s.manufacturer_id, p.product_name, p.product_code, p.category, "
        "u.company_name AS manufacturer_name, s.pack_size, s.pack_quantity, s.pack_unit, "
        "COUNT(*) AS lots, SUM(s.quantity_received) AS received, "
        "SUM(s.quantity_available) AS available, SUM(s.quantity_reserved) AS reserved, "
        "SUM(s.quantity_dispatched) AS dispatched, MAX(s.selling_price) AS selling_price, "
        "MAX(s.purchase_price) AS purchase_price, MAX(s.first_received_at) AS last_received "
        "FROM distributor_stock s JOIN products p ON p.id = s.product_id "
        "JOIN users u ON u.id = s.manufacturer_id WHERE s.distributor_id = %s"
    )
    params = [distributor_id]
    if q:
        sql += " AND (p.product_name LIKE %s OR p.product_code LIKE %s OR u.company_name LIKE %s)"
        params.extend([like_pattern(q)] * 3)
    sql += (" GROUP BY s.product_id, s.manufacturer_id, p.product_name, p.product_code, "
            "p.category, u.company_name, s.pack_size, s.pack_quantity, s.pack_unit "
            "ORDER BY p.product_name, s.pack_unit, s.pack_quantity")
    rows = query_all(sql, params)
    for row in rows:
        for key in ("lots", "received", "available", "reserved", "dispatched"):
            row[key] = int(row[key])
        row["on_hand"] = row["available"] + row["reserved"]
        row["available_volume"] = round_quantity(Decimal(row["pack_quantity"]) * row["available"])
        row.update(price_figures(row["purchase_price"], row["selling_price"]))
    return rows


def price_figures(purchase, selling):
    """Profit per pack = selling - purchase; margin % = profit / selling x 100."""
    purchase, selling = Decimal(purchase), Decimal(selling)
    profit = selling - purchase
    margin = ((profit / selling) * 100).quantize(Decimal("0.01"), ROUND_HALF_UP) if selling else None
    return {"profit_per_pack": profit, "margin_percent": margin,
            "min_price": purchase + Decimal("0.01")}


# --- Dealer profit (customer sales) -----------------------------------------------------------
_SOLD_LINES = (
    "SELECT i.id, i.product_id, i.product_name, i.product_code, i.pack_size, i.pack_unit, "
    "i.pack_quantity, i.quantity, i.unit_price, "
    # Lines accepted before the purchase cost was recorded: cost of the lots they reserved.
    "COALESCE(i.purchase_cost, (SELECT SUM(a.quantity * s.purchase_price) FROM order_allocations a "
    "  JOIN distributor_stock s ON s.id = a.distributor_stock_id WHERE a.order_item_id = i.id "
    "  AND a.status = 'DISPATCHED')) AS purchase_cost, "
    # Packs back in free stock (inspected SELLABLE; older requests: a RETURN) ...
    "(SELECT COALESCE(SUM(COALESCE(r.qty_sellable, IF(r.request_type = 'RETURN', r.quantity, 0))), 0) "
    "  FROM return_requests r WHERE r.order_item_id = i.id "
    "  AND r.status IN ('INSPECTED', 'COMPLETED')) AS returned, "
    # ... and packs taken back but not for sale (written off).
    "(SELECT COALESCE(SUM(r.quantity - COALESCE(r.qty_sellable, "
    "  IF(r.request_type = 'RETURN', r.quantity, 0))), 0) FROM return_requests r "
    "  WHERE r.order_item_id = i.id AND r.status IN ('INSPECTED', 'COMPLETED')) AS damaged, "
    # What was given back for those packs: the paid refund, else their full price.
    "(SELECT COALESCE(SUM(COALESCE((SELECT f.amount FROM refunds f WHERE "
    "  f.return_request_id = r.id AND f.status = 'PAID'), r.quantity * i.unit_price)), 0) "
    "  FROM return_requests r WHERE r.order_item_id = i.id "
    "  AND r.status IN ('INSPECTED', 'COMPLETED')) AS given_back "
    "FROM order_items i JOIN orders o ON o.id = i.order_id "
    "WHERE o.supplier_id = %s AND o.order_type = 'DEALER_PURCHASE' AND o.status = 'DELIVERED'"
)


def profit(distributor_id):
    """The dealer's profit from completed (delivered) customer sales.

    Pending, cancelled or rejected orders are not counted. Completed returns are
    taken off once inspected: a pack back in SELLABLE stock reverses its sale and
    its cost; a pack not fit for sale (quarantined, damaged, expired) reverses its
    sale but its cost remains a loss. The sale is reversed by the refund actually
    paid, or by the full price when nothing was refunded.
        Total profit = total customer sales - total purchase cost.
    Returns {"sales", "cost", "profit", "margin_percent", "packs", "lines": [...]}
    with one line per product and pack size."""
    groups = {}
    for row in query_all(_SOLD_LINES + " ORDER BY i.product_name, i.pack_unit, i.pack_quantity",
                         (distributor_id,)):
        quantity = int(row["quantity"])
        returned, damaged = int(row["returned"]), int(row["damaged"])
        unit_cost = Decimal(row["purchase_cost"] or 0) / quantity
        sold = max(quantity - returned - damaged, 0)
        key = (row["product_id"], row["pack_size"])
        g = groups.setdefault(key, {
            "product_id": row["product_id"], "product_name": row["product_name"],
            "product_code": row["product_code"], "pack_size": row["pack_size"],
            "packs": 0, "sales": Decimal("0"), "cost": Decimal("0"),
            "cost_of_sold": Decimal("0"), "returned": 0, "damaged": 0})
        g["packs"] += sold
        g["returned"] += returned
        g["damaged"] += damaged
        # Sales: the line's value minus what was given back for returned packs (a
        # partial refund keeps part of the sale).
        g["sales"] += Decimal(row["unit_price"]) * quantity - Decimal(row["given_back"])
        g["cost"] += unit_cost * max(quantity - returned, 0)
        g["cost_of_sold"] += unit_cost * sold
    lines = []
    for g in groups.values():
        g["sales"] = g["sales"].quantize(PRICE_PLACES, ROUND_HALF_UP)
        g["cost"] = g["cost"].quantize(PRICE_PLACES, ROUND_HALF_UP)
        g["profit"] = g["sales"] - g["cost"]
        packs = g["packs"]
        g["selling_price"] = (g["sales"] / packs).quantize(PRICE_PLACES, ROUND_HALF_UP) if packs else None
        g["purchase_price"] = ((g["cost_of_sold"] / packs).quantize(PRICE_PLACES, ROUND_HALF_UP)
                               if packs else None)
        g["profit_per_pack"] = (g["selling_price"] - g["purchase_price"]) if packs else None
        g["damage_loss"] = (g["cost"] - g["cost_of_sold"]).quantize(PRICE_PLACES, ROUND_HALF_UP)
        lines.append(g)
    sales = sum((g["sales"] for g in lines), Decimal("0"))
    cost = sum((g["cost"] for g in lines), Decimal("0"))
    total = sales - cost
    return {"sales": sales, "cost": cost, "profit": total,
            "margin_percent": ((total / sales) * 100).quantize(Decimal("0.01"), ROUND_HALF_UP)
            if sales else None,
            "packs": sum(g["packs"] for g in lines), "lines": lines}


def lots(distributor_id):
    """Each received lot with its production batch and passport."""
    return query_all(
        "SELECT s.*, p.product_name, p.product_code, b.batch_code, b.expiry_date, "
        "(SELECT d.passport_code FROM digital_product_passports d WHERE d.batch_id = s.batch_id "
        " AND d.status = 'ACTIVE' LIMIT 1) AS passport_code "
        "FROM distributor_stock s JOIN products p ON p.id = s.product_id "
        "JOIN production_batches b ON b.id = s.batch_id "
        "WHERE s.distributor_id = %s ORDER BY s.first_received_at DESC, s.id DESC",
        (distributor_id,),
    )


def movements(distributor_id, limit=50):
    rows = query_all(
        "SELECT m.*, p.product_name, s.pack_size, b.batch_code, o.order_number, "
        "u.full_name AS performed_by_name "
        "FROM distributor_stock_movements m JOIN distributor_stock s ON s.id = m.stock_id "
        "JOIN products p ON p.id = s.product_id JOIN production_batches b ON b.id = s.batch_id "
        "LEFT JOIN orders o ON o.id = m.order_id LEFT JOIN users u ON u.id = m.performed_by "
        "WHERE m.distributor_id = %s ORDER BY m.created_at DESC, m.id DESC LIMIT %s",
        (distributor_id, limit),
    )
    for row in rows:
        row["label"], row["icon"] = MOVEMENT_TYPES[row["movement_type"]]
    return rows


def stats(distributor_id):
    row = query_one(
        "SELECT COALESCE(SUM(quantity_available), 0) AS free, "
        "COALESCE(SUM(quantity_reserved), 0) AS committed, "
        "COUNT(DISTINCT product_id, pack_size) AS items "
        "FROM distributor_stock WHERE distributor_id = %s", (distributor_id,),
    )
    free, committed = int(row["free"]), int(row["committed"])
    return {"free": free, "committed": committed, "on_hand": free + committed,
            "items": int(row["items"])}


# --- Inventory page: one row per received batch ---------------------------------------------
IN_STOCK, LOW_STOCK, OUT_OF_STOCK = "IN_STOCK", "LOW_STOCK", "OUT_OF_STOCK"
STOCK_STATUSES = {IN_STOCK: "In Stock", LOW_STOCK: "Low Stock", OUT_OF_STOCK: "Out of Stock"}
INVENTORY_LOW_PACKS = 5  # same "low stock" line as the rest of CoatWise (1 to 5 packs free)
_LITRES_PER_UNIT = {"L": Decimal("1"), "ml": Decimal("0.001")}


def stock_status(buckets):
    if buckets <= 0:
        return OUT_OF_STOCK
    return LOW_STOCK if buckets <= INVENTORY_LOW_PACKS else IN_STOCK


def inventory(distributor_id, q="", status=""):
    """The dealer's own stock, one row per production batch received.

    Only rows of ``distributor_stock`` (packs actually delivered to this dealer)
    are listed, never the manufacturer's stock. "Available buckets" are the free
    packs (received minus reserved for customer orders minus dispatched); a batch
    that may not be sold (expired, recalled or not quality-approved) has none."""
    sql = (
        "SELECT s.id, s.product_id, p.product_name, p.product_code, b.batch_code, b.expiry_date, "
        "s.pack_size, s.pack_quantity, s.pack_unit, s.quantity_received, s.quantity_available, "
        "s.quantity_reserved, s.quantity_dispatched, s.selling_price, s.purchase_price, "
        f"CASE WHEN {sellable('s')} THEN 1 ELSE 0 END AS can_sell "
        "FROM distributor_stock s JOIN products p ON p.id = s.product_id "
        "JOIN production_batches b ON b.id = s.batch_id WHERE s.distributor_id = %s"
    )
    params = [distributor_id]
    if q:
        sql += " AND (p.product_name LIKE %s OR p.product_code LIKE %s OR b.batch_code LIKE %s)"
        params.extend([like_pattern(q)] * 3)
    sql += " ORDER BY p.product_name, s.pack_unit, s.pack_quantity, b.batch_code"
    rows = []
    for row in query_all(sql, params):
        row["can_sell"] = bool(row["can_sell"])
        free = int(row["quantity_available"])
        row["buckets"] = free if row["can_sell"] else 0
        row["held_back"] = free - row["buckets"]  # free packs of an unsellable batch
        per = _LITRES_PER_UNIT.get(row["pack_unit"])
        row["litres"] = (round_quantity(Decimal(row["pack_quantity"]) * per * row["buckets"])
                         if per is not None else None)
        row["return_held"] = return_held(distributor_id, stock_id=row["id"])
        # On the dealer's shelf: free + reserved for customer orders + held for returns.
        row["total"] = free + int(row["quantity_reserved"]) + row["return_held"]
        row["status"] = stock_status(row["buckets"])
        row["status_label"] = STOCK_STATUSES[row["status"]]
        if status and row["status"] != status:
            continue
        rows.append(row)
    return rows


def inventory_totals(rows):
    litres = [r["litres"] for r in rows if r["litres"] is not None]
    return {
        "products": len({r["product_id"] for r in rows}),
        "buckets": sum(r["buckets"] for r in rows),
        "total": sum(r["total"] for r in rows),
        "return_held": sum(r["return_held"] for r in rows),
        "litres": round_quantity(sum(litres, Decimal("0"))),
        "low": sum(1 for r in rows if r["status"] == LOW_STOCK),
        "out": sum(1 for r in rows if r["status"] == OUT_OF_STOCK),
    }

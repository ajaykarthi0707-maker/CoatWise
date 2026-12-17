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
from modules.catalog_common import PRICE_PLACES, CatalogError, like_pattern, round_quantity

def sellable(alias):
    """SQL condition: the stock row ``alias`` comes from a batch that may be sold -
    not one that FAILED quality control, nor one whose passport was revoked
    (a recall). Used for manufacturer lots and distributor stock alike."""
    return (f"NOT EXISTS (SELECT 1 FROM quality_tests qt WHERE qt.batch_id = {alias}.batch_id "
            "AND qt.status = 'FAILED') AND NOT EXISTS (SELECT 1 FROM digital_product_passports "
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


def _record(distributor_id, user_id, stock_id, movement_type, change, balance, order_id, reason):
    execute(
        "INSERT INTO distributor_stock_movements (distributor_id, stock_id, movement_type, "
        "quantity_change, balance_after, order_id, reason, performed_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (distributor_id, stock_id, movement_type, change, balance, order_id,
         (reason or None) and reason[:REASON_MAX], user_id),
    )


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
    """Set the price dealers pay for one product and pack size (all its lots)."""
    price = Decimal(price).quantize(PRICE_PLACES, rounding=ROUND_HALF_UP)
    found = query_one(
        "SELECT COUNT(*) AS n FROM distributor_stock WHERE distributor_id = %s "
        "AND product_id = %s AND pack_size = %s", (distributor_id, product_id, pack_size),
    )["n"]
    if not found:
        raise CatalogError("You do not stock this product and pack size.", http_status=404)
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
    return rows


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

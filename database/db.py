"""MySQL access layer for CoatWise.

One connection is opened per request (stored on ``flask.g``) and closed when
the request ends. Every query goes through the helpers below, which always use
parameterized statements - values are never formatted into SQL strings.
"""
import os
import re
from contextlib import contextmanager

import pymysql
from flask import current_app, g
from pymysql.cursors import DictCursor

SCHEMA_PATH = os.path.join(os.path.dirname(__file__), "schema.sql")
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_]+$")
_TIME_ZONE = re.compile(r"^[+-]\d{2}:\d{2}$")


def _ssl_options(cfg):
    """TLS settings for the connection, or None for a plain local MySQL one."""
    ca = cfg.get("DB_SSL_CA")
    if not ca and cfg.get("DB_SSL"):
        import certifi  # CA bundle that works on any host (e.g. Linux cloud)
        ca = certifi.where()
    if not ca:
        return None
    return {"ca": ca, "check_hostname": True}


def _init_command(cfg):
    """SET time_zone for the session when DB_TIME_ZONE is set (e.g. +05:30)."""
    tz = cfg.get("DB_TIME_ZONE")
    if not tz:
        return None
    if not _TIME_ZONE.match(tz):
        raise ValueError("DB_TIME_ZONE must look like +05:30.")
    return f"SET time_zone = '{tz}'"


def _connect(with_database=True):
    cfg = current_app.config
    ssl_options = _ssl_options(cfg)

    return pymysql.connect(
        host=cfg["DB_HOST"],
        port=cfg["DB_PORT"],
        user=cfg["DB_USER"],
        password=cfg["DB_PASSWORD"],
        database=cfg["DB_NAME"] if with_database else None,
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=True,
        ssl=ssl_options,
        init_command=_init_command(cfg),
    )


def get_db():
    """Return the connection for the current request, opening it if needed."""
    if "db" not in g:
        g.db = _connect()
    return g.db


def close_db(_exc=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def shared_lock_clause():
    """" FOR SHARE" on MySQL. TiDB does not support FOR SHARE (it would be a
    no-op read of an older snapshot), so there the locking read is FOR UPDATE,
    which also reads the latest committed rows."""
    return " FOR UPDATE" if "TiDB" in (get_db().server_version or "") else " FOR SHARE"


def query_one(sql, params=()):
    with get_db().cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()


def query_all(sql, params=()):
    with get_db().cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def execute(sql, params=()):
    """Run an INSERT/UPDATE/DELETE. Returns (affected_rows, last_insert_id)."""
    with get_db().cursor() as cur:
        affected = cur.execute(sql, params)
        return affected, cur.lastrowid


@contextmanager
def transaction():
    """Run the enclosed queries as one unit: all are committed, or none are.

    The connection normally autocommits; START TRANSACTION suspends that until
    COMMIT or ROLLBACK. Any exception rolls everything back and is re-raised.

    Nested use joins the transaction already open (a second START TRANSACTION
    would silently commit the first), so a service that runs in its own
    transaction can also be one step of a larger one, such as reserving the
    stock of every line of an order.
    """
    conn = get_db()
    if g.get("tx_depth"):
        g.tx_depth += 1
        try:
            yield conn
        finally:
            g.tx_depth -= 1
        return
    conn.begin()
    g.tx_depth = 1
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()
    finally:
        g.tx_depth = 0


def init_db():
    """Create the database and tables from schema.sql (safe to run repeatedly)."""
    db_name = current_app.config["DB_NAME"]
    if not _IDENTIFIER.match(db_name):
        raise ValueError("DB_NAME may contain only letters, digits and underscores.")

    with open(SCHEMA_PATH, encoding="utf-8") as fh:
        script = fh.read()

    # schema.sql is written for the default database name; honour DB_NAME.
    script = script.replace("coatwise_db", db_name)
    script = re.sub(r"--[^\n]*", "", script)
    statements = [s.strip() for s in script.split(";") if s.strip()]

    conn = _connect(with_database=False)
    try:
        with conn.cursor() as cur:
            for statement in statements:
                cur.execute(statement)
            _upgrade(cur, db_name)
    finally:
        conn.close()


# Additive changes for databases created before a column or value existed.
# Each runs only when needed and never removes or rewrites existing data.
MOVEMENT_TYPES_SQL = (
    "ENUM('OPENING', 'STOCK_EDIT', 'ADJUSTMENT_IN', 'ADJUSTMENT_OUT', "
    "'PRODUCTION_CONSUMPTION', 'PRODUCTION_OUTPUT', 'RESERVATION', 'RESERVATION_RELEASE', "
    "'DISPATCH', 'PURCHASE', 'RETURN') NOT NULL"
)
DEALER_MOVEMENT_TYPES_SQL = (
    "ENUM('RECEIPT', 'RESERVATION', 'RESERVATION_RELEASE', 'DISPATCH', 'RETURN') NOT NULL"
)


def _upgrade(cur, db_name):
    # Simplification Stage 3: raw material purchases get their own movement type.
    cur.execute(
        "SELECT COLUMN_TYPE AS t FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s "
        "AND TABLE_NAME = 'inventory_transactions' AND COLUMN_NAME = 'movement_type'",
        (db_name,),
    )
    row = cur.fetchone()
    if row and "'RETURN'" not in row["t"]:
        cur.execute(f"ALTER TABLE `{db_name}`.inventory_transactions "
                    f"MODIFY movement_type {MOVEMENT_TYPES_SQL}")
    # Batch expiry: completed batches get an expiry date. Existing completed batches
    # take their passport's expiry date, or else the default shelf life from completion.
    cur.execute("SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s AND "
                "TABLE_NAME = 'production_batches' AND COLUMN_NAME = 'expiry_date'", (db_name,))
    if cur.fetchone() is None:
        cur.execute(f"ALTER TABLE `{db_name}`.production_batches "
                    "ADD COLUMN expiry_date DATE NULL AFTER completed_at")
        months = int(current_app.config.get("BATCH_SHELF_LIFE_MONTHS", 24))
        cur.execute(
            f"UPDATE `{db_name}`.production_batches b LEFT JOIN `{db_name}`."
            "digital_product_passports p ON p.batch_id = b.id "
            "SET b.expiry_date = COALESCE(p.expiry_date, "
            "DATE_ADD(DATE(b.completed_at), INTERVAL %s MONTH)) "
            "WHERE b.status = 'COMPLETED' AND b.completed_at IS NOT NULL", (months,))
    # Shelf life per product (NULL = the default for its category). Added once,
    # together with a one-off repair: a passport issued without an expiry date
    # takes its batch's expiry date (manufacturing date + shelf life). Passports
    # that already have a date, and every other passport field, are left as they are.
    cur.execute("SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s AND "
                "TABLE_NAME = 'products' AND COLUMN_NAME = 'shelf_life_months'", (db_name,))
    if cur.fetchone() is None:
        cur.execute(f"ALTER TABLE `{db_name}`.products "
                    "ADD COLUMN shelf_life_months SMALLINT UNSIGNED NULL AFTER base_price")
        cur.execute(
            f"UPDATE `{db_name}`.digital_product_passports p JOIN `{db_name}`."
            "production_batches b ON b.id = p.batch_id SET p.expiry_date = b.expiry_date "
            "WHERE p.expiry_date IS NULL AND b.expiry_date > p.manufacturing_date")
    # Paint Packaging: the five empty-bucket raw materials are marked with their size.
    cur.execute("SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s AND "
                "TABLE_NAME = 'raw_materials' AND COLUMN_NAME = 'bucket_litres'", (db_name,))
    if cur.fetchone() is None:
        cur.execute(f"ALTER TABLE `{db_name}`.raw_materials "
                    "ADD COLUMN bucket_litres TINYINT UNSIGNED NULL AFTER storage_location, "
                    "ADD UNIQUE KEY uq_materials_bucket (manufacturer_id, bucket_litres)")
    # Dealer profit: the purchase cost of each customer order line.
    cur.execute("SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s AND "
                "TABLE_NAME = 'order_items' AND COLUMN_NAME = 'purchase_cost'", (db_name,))
    if cur.fetchone() is None:
        cur.execute(f"ALTER TABLE `{db_name}`.order_items "
                    "ADD COLUMN purchase_cost DECIMAL(14, 2) NULL AFTER line_total")
    # Return requests: returned packs move back into stock as 'RETURN'.
    cur.execute(
        "SELECT COLUMN_TYPE AS t FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s "
        "AND TABLE_NAME = 'distributor_stock_movements' AND COLUMN_NAME = 'movement_type'",
        (db_name,),
    )
    row = cur.fetchone()
    if row and "'RETURN'" not in row["t"]:
        cur.execute(f"ALTER TABLE `{db_name}`.distributor_stock_movements "
                    f"MODIFY movement_type {DEALER_MOVEMENT_TYPES_SQL}")
    # Payments: orders get a payment status (existing orders start unpaid).
    _add_column(cur, db_name, "orders", "payment_status",
                "ENUM('UNPAID', 'PAID', 'REFUND_REQUESTED', 'REFUNDED') NOT NULL "
                "DEFAULT 'UNPAID' AFTER total_amount")
    # Cancellation requests for confirmed orders.
    previous = "closed_reason"
    for column, definition in (
            ("cancel_request_status", "ENUM('PENDING', 'APPROVED', 'REJECTED') NULL"),
            ("cancel_request_reason", "VARCHAR(500) NULL"),
            ("cancel_request_response", "VARCHAR(500) NULL"),
            ("cancel_requested_at", "DATETIME NULL"),
            ("cancel_decided_at", "DATETIME NULL")):
        _add_column(cur, db_name, "orders", column, f"{definition} AFTER {previous}")
        previous = column
    # Returns and refunds: received and inspected steps, and the inspection result.
    return_statuses = ("ENUM('PENDING', 'APPROVED', 'RECEIVED', 'INSPECTED', 'REJECTED', "
                       "'COMPLETED', 'CANCELLED')")
    for table, column, extra in (("return_requests", "status", " NOT NULL DEFAULT 'PENDING'"),
                                 ("return_request_events", "status", " NOT NULL")):
        cur.execute("SELECT COLUMN_TYPE AS t FROM information_schema.COLUMNS WHERE "
                    "TABLE_SCHEMA = %s AND TABLE_NAME = %s AND COLUMN_NAME = %s",
                    (db_name, table, column))
        row = cur.fetchone()
        if row and "'CANCELLED'" not in row["t"]:
            cur.execute(f"ALTER TABLE `{db_name}`.`{table}` MODIFY `{column}` "
                        f"{return_statuses}{extra}")
    previous = "decided_at"
    for column, definition in (
            ("received_at", "DATETIME NULL"), ("inspected_at", "DATETIME NULL"),
            ("inspected_by", "INT UNSIGNED NULL"), ("opened_packs", "INT UNSIGNED NULL"),
            ("qty_sellable", "INT UNSIGNED NULL"), ("qty_quarantined", "INT UNSIGNED NULL"),
            ("qty_damaged", "INT UNSIGNED NULL"), ("qty_expired", "INT UNSIGNED NULL"),
            ("inspection_note", "VARCHAR(500) NULL")):
        _add_column(cur, db_name, "return_requests", column, f"{definition} AFTER {previous}")
        previous = column
    # Several products in one return request; what a dealer's return took at receipt.
    _add_column(cur, db_name, "return_requests", "group_number",
                "VARCHAR(30) NULL AFTER request_number")
    _add_column(cur, db_name, "return_requests", "stock_taken",
                "INT UNSIGNED NULL AFTER inspection_note")
    _add_column(cur, db_name, "return_requests", "held_taken",
                "INT UNSIGNED NULL AFTER stock_taken")
    cur.execute("SELECT 1 FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = %s AND "
                "TABLE_NAME = 'return_requests' AND INDEX_NAME = 'idx_returns_group'", (db_name,))
    if cur.fetchone() is None:
        cur.execute(f"ALTER TABLE `{db_name}`.return_requests "
                    "ADD KEY idx_returns_group (group_number)")
    # Dealer -> manufacturer returns hold the packs from the request on: each stock
    # movement names the return request it belongs to, so a release goes back to
    # exactly the batches the packs came from.
    _add_column(cur, db_name, "distributor_stock_movements", "return_request_id",
                "INT UNSIGNED NULL AFTER order_id")
    cur.execute("SELECT 1 FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = %s AND "
                "TABLE_NAME = 'distributor_stock_movements' AND INDEX_NAME = 'idx_dmoves_return'",
                (db_name,))
    if cur.fetchone() is None:
        cur.execute(f"ALTER TABLE `{db_name}`.distributor_stock_movements "
                    "ADD KEY idx_dmoves_return (return_request_id)")
    # Historical bucket costing: the empty bucket's price when it was used.
    _add_column(cur, db_name, "packaging_run_items", "bucket_unit_cost",
                "DECIMAL(12, 2) NULL AFTER finished_good_id")
    _add_column(cur, db_name, "packaging_run_items", "bucket_cost_source",
                "ENUM('PACKING', 'BACKFILL') NULL AFTER bucket_unit_cost")
    # Older runs (once): the price the profit report used until now, frozen.
    cur.execute(f"UPDATE `{db_name}`.packaging_run_items pi "
                f"JOIN `{db_name}`.raw_materials rm ON rm.id = pi.raw_material_id "
                "SET pi.bucket_unit_cost = rm.unit_price, pi.bucket_cost_source = 'BACKFILL' "
                "WHERE pi.bucket_unit_cost IS NULL")
    # A dealer may send every pack of a lot back: its received count can reach 0.
    cur.execute("SELECT CHECK_CLAUSE AS c FROM information_schema.CHECK_CONSTRAINTS "
                "WHERE CONSTRAINT_SCHEMA = %s AND CONSTRAINT_NAME = 'chk_dstock_received'",
                (db_name,))
    row = cur.fetchone()
    if row and ">=" not in row["c"]:
        cur.execute(f"ALTER TABLE `{db_name}`.distributor_stock DROP CHECK chk_dstock_received, "
                    "ADD CONSTRAINT chk_dstock_received CHECK (quantity_received >= 0)")
    _upgrade_costs(cur, db_name)


def _upgrade_costs(cur, db_name):
    """Water charges as an expense type, and the water and empty-bucket costs on
    each batch's cost record (existing records get 0 until they are refreshed)."""
    cur.execute("SELECT COLUMN_TYPE AS t FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s "
                "AND TABLE_NAME = 'production_expenses' AND COLUMN_NAME = 'category'", (db_name,))
    row = cur.fetchone()
    if row and "'WATER'" not in row["t"]:
        cur.execute(f"ALTER TABLE `{db_name}`.production_expenses MODIFY category "
                    "ENUM('LABOUR', 'ELECTRICITY', 'MACHINERY', 'PACKAGING', 'OTHER', 'WATER') "
                    "NOT NULL")
    _add_column(cur, db_name, "production_costs", "water_cost",
                "DECIMAL(14, 2) NOT NULL DEFAULT 0 AFTER other_cost")
    if _add_column(cur, db_name, "production_costs", "bucket_cost",
                   "DECIMAL(14, 2) NOT NULL DEFAULT 0 AFTER water_cost"):
        # Once: batches already packed get their buckets at the price saved at
        # packing (not when a packaging expense already paid for them).
        cur.execute(
            f"UPDATE `{db_name}`.production_costs c JOIN (SELECT r.batch_id, "
            "SUM(pi.buckets * COALESCE(pi.bucket_unit_cost, 0)) AS cost "
            f"FROM `{db_name}`.packaging_run_items pi JOIN `{db_name}`.packaging_runs r "
            "ON r.id = pi.run_id GROUP BY r.batch_id) k ON k.batch_id = c.batch_id "
            "SET c.bucket_cost = ROUND(k.cost, 2) WHERE c.packaging_cost = 0")
        # Single-table update: assignments run left to right.
        cur.execute(f"UPDATE `{db_name}`.production_costs SET total_cost = total_cost + bucket_cost, "
                    "cost_per_unit = CASE WHEN quantity > 0 THEN ROUND(total_cost / quantity, 4) "
                    "ELSE cost_per_unit END WHERE bucket_cost > 0")


def _add_column(cur, db_name, table, column, definition):
    """Add a column only when it is missing; existing rows get its default."""
    cur.execute("SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s "
                "AND TABLE_NAME = %s AND COLUMN_NAME = %s", (db_name, table, column))
    if cur.fetchone() is None:
        cur.execute(f"ALTER TABLE `{db_name}`.`{table}` ADD COLUMN `{column}` {definition}")
        return True
    return False


def init_app(app):
    app.teardown_appcontext(close_db)

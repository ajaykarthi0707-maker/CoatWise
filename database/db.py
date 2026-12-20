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


def _connect(with_database=True):
    cfg = current_app.config
    return pymysql.connect(
        host=cfg["DB_HOST"],
        port=cfg["DB_PORT"],
        user=cfg["DB_USER"],
        password=cfg["DB_PASSWORD"],
        database=cfg["DB_NAME"] if with_database else None,
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=True,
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


def _add_column(cur, db_name, table, column, definition):
    """Add a column only when it is missing; existing rows get its default."""
    cur.execute("SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s "
                "AND TABLE_NAME = %s AND COLUMN_NAME = %s", (db_name, table, column))
    if cur.fetchone() is None:
        cur.execute(f"ALTER TABLE `{db_name}`.`{table}` ADD COLUMN `{column}` {definition}")


def init_app(app):
    app.teardown_appcontext(close_db)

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
    finally:
        conn.close()


def init_app(app):
    app.teardown_appcontext(close_db)

"""Business Data Reset (Admin only): delete every business record and start fresh.

DATA ONLY. No table, column, key, constraint or database is ever dropped or
altered (apart from resetting the AUTO_INCREMENT counter of a business table
once it is empty), and no file of the application is touched.

What is kept - the system tables:
  * users           - the Admin always; business accounts unless the Admin
                      also asks to delete them,
  * login_attempts  - sign-in security data,
  * activity_log    - the account history (rows of deleted accounts go with them).
Everything else in the database is business data (products, raw materials,
formulations, production, inventory, costs, quality, passports, orders,
dispatches, distributor stock...). The business tables are read from the
database itself, so a table added by a later phase is included automatically,
and they are emptied children first, following the foreign keys, in ONE
transaction: either everything is deleted or nothing is.

Workflow (pages under /admin/reset-data):
  1. Backup question: YES - take a backup / NO - continue without / CANCEL.
     YES writes a complete SQL backup of every table (business and system),
     verifies it by reading it back, and offers it for download. If the backup
     fails or cannot be verified the reset stops.
  2. Final confirmation: CONFIRM RESET / CANCEL. The confirmation carries a
     one-time token issued at step 1, valid for 30 minutes.
  3. Reset, then a summary of what was deleted.

A backup can be restored with:  flask --app app restore-backup <file>
(or the mysql client: mysql -u root -p coatwise_db < <file>).
"""
import hashlib
import json
import os
import re
import secrets
import time
from datetime import datetime

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from flask_login import current_user
import pymysql

from database.db import _connect, execute, query_all, query_one, transaction
from modules.activity import log_activity
from modules.role_management import ROLE_ADMIN, role_required

data_reset_bp = Blueprint("data_reset", __name__, url_prefix="/admin/reset-data")

SYSTEM_TABLES = ("users", "login_attempts", "activity_log")
ACTION_DATA_RESET = "DATA_RESET"
TOKEN_LIFETIME = 30 * 60  # seconds between the backup question and the confirmation
BACKUP_NAME = re.compile(r"^coatwise-backup-\d{8}-\d{6}(-\d+)?\.sql$")
ROWS_PER_INSERT = 200
MAX_INSERT_CHARS = 4 * 1024 * 1024  # one INSERT statement in the backup
END_MARKER = "-- End of CoatWise backup"


class BackupError(Exception):
    pass


def backup_dir():
    folder = current_app.config.get("BACKUP_DIR") or os.path.join(current_app.root_path, "backups")
    os.makedirs(folder, exist_ok=True)
    return folder


# --- Which tables hold business data ------------------------------------------------------
def all_tables():
    return [list(r.values())[0] for r in query_all("SHOW FULL TABLES WHERE Table_type = 'BASE TABLE'")]


def business_tables():
    """Every table except the system tables, ordered so that a table comes
    before the tables it references (children first): deleting in this order
    never breaks a foreign key."""
    tables = [t for t in all_tables() if t not in SYSTEM_TABLES]
    refs = {t: set() for t in tables}  # table -> business tables it references
    for row in query_all(
            "SELECT DISTINCT TABLE_NAME AS child, REFERENCED_TABLE_NAME AS parent "
            "FROM information_schema.KEY_COLUMN_USAGE WHERE TABLE_SCHEMA = DATABASE() "
            "AND REFERENCED_TABLE_NAME IS NOT NULL"):
        if row["child"] in refs and row["parent"] in refs and row["child"] != row["parent"]:
            refs[row["child"]].add(row["parent"])
    ordered, remaining = [], set(tables)
    while remaining:
        # Tables no remaining table references can be emptied now.
        ready = sorted(t for t in remaining
                       if not any(t in refs[other] for other in remaining if other != t))
        if not ready:
            raise RuntimeError("Circular foreign keys between business tables: "
                               + ", ".join(sorted(remaining)))
        ordered.extend(ready)
        remaining -= set(ready)
    return ordered


def table_counts(tables=None):
    return {t: query_one(f"SELECT COUNT(*) AS n FROM `{t}`")["n"]
            for t in (tables or all_tables())}


def account_counts():
    rows = query_all("SELECT role, COUNT(*) AS n FROM users GROUP BY role")
    return {r["role"]: r["n"] for r in rows}


# --- Backup -------------------------------------------------------------------------------
def _columns(cursor, table):
    """Columns that can be inserted (generated columns are computed by MySQL)."""
    cursor.execute(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
        "AND TABLE_NAME = %s AND GENERATION_EXPRESSION = '' ORDER BY ORDINAL_POSITION",
        (table,))
    return [r["COLUMN_NAME"] for r in cursor.fetchall()]


def create_backup(folder=None):
    """Write a complete, consistent SQL backup of every table and verify it.

    Returns {"filename", "path", "sha256", "size", "tables", "rows"}. Raises
    BackupError if it cannot be written or verified (nothing is then deleted).
    """
    partial = None
    conn = None
    try:
        folder = folder or backup_dir()
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        filename = f"coatwise-backup-{stamp}.sql"
        n = 1
        while os.path.exists(os.path.join(folder, filename)):
            n += 1
            filename = f"coatwise-backup-{stamp}-{n}.sql"
        path = os.path.join(folder, filename)
        partial = path + ".part"
        conn = _connect()
        with conn.cursor() as cur:
            # One consistent snapshot of the whole database.
            cur.execute("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            # TiDB does not accept READ ONLY here; the snapshot alone is the same
            # consistent read, and this backup only reads.
            read_only = "" if "TiDB" in (conn.server_version or "") else ", READ ONLY"
            cur.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT" + read_only)
            cur.execute("SHOW FULL TABLES WHERE Table_type = 'BASE TABLE'")
            tables = [list(r.values())[0] for r in cur.fetchall()]
            counts = {}
            for table in tables:
                cur.execute(f"SELECT COUNT(*) AS n FROM `{table}`")
                counts[table] = cur.fetchone()["n"]
            manifest = {"database": current_app.config["DB_NAME"], "tables": counts,
                        "rows": sum(counts.values())}
            with open(partial, "w", encoding="utf-8", newline="\n") as out:
                out.write("-- CoatWise database backup (all tables, data only)\n")
                out.write(f"-- Created: {datetime.now().isoformat(timespec='seconds')}\n")
                out.write(f"-- Manifest: {json.dumps(manifest, sort_keys=True)}\n")
                out.write("-- Restore: flask --app app restore-backup <this file>\n")
                out.write("SET NAMES utf8mb4;\nSET FOREIGN_KEY_CHECKS = 0;\n")
                for table in tables:
                    columns = _columns(cur, table)
                    column_sql = ", ".join(f"`{c}`" for c in columns)
                    out.write(f"-- Table `{table}`: {counts[table]} rows\n")
                    out.write(f"DELETE FROM `{table}`;\n")
                    cur.execute(f"SELECT {column_sql} FROM `{table}`")
                    batch, size = [], 0
                    for row in cur.fetchall():
                        batch.append("(" + ", ".join(conn.escape(row[c]) for c in columns) + ")")
                        size += len(batch[-1])
                        # Also split on size, so rows with stored files (photos up to
                        # about 1 MB each) stay well inside the server's packet limit.
                        if len(batch) == ROWS_PER_INSERT or size >= MAX_INSERT_CHARS:
                            out.write(f"INSERT INTO `{table}` ({column_sql}) VALUES\n"
                                      + ",\n".join(batch) + ";\n")
                            batch, size = [], 0
                    if batch:
                        out.write(f"INSERT INTO `{table}` ({column_sql}) VALUES\n"
                                  + ",\n".join(batch) + ";\n")
                out.write("SET FOREIGN_KEY_CHECKS = 1;\n")
                out.write(END_MARKER + "\n")
                out.flush()
                os.fsync(out.fileno())
            conn.rollback()
        os.replace(partial, path)
    except Exception as exc:  # noqa: BLE001 - any failure stops the reset
        if partial and os.path.exists(partial):
            os.remove(partial)
        raise BackupError(f"The backup could not be written: {exc}") from exc
    finally:
        if conn is not None:
            conn.close()
    result = verify_backup(path, manifest)
    return {"filename": filename, "path": path, **result}


def read_manifest(path):
    with open(path, encoding="utf-8", newline="\n") as fh:
        for line in fh:
            if line.startswith("-- Manifest: "):
                return json.loads(line[len("-- Manifest: "):])
            if not line.startswith("--"):
                break
    raise BackupError("The file is not a CoatWise backup (no manifest).")


def verify_backup(path, expected=None):
    """Read the backup back: every table and every row the manifest lists must
    be in it, and the file must be complete. Returns sha256, size and counts."""
    try:
        manifest = read_manifest(path)
        if expected is not None and manifest != expected:
            raise BackupError("The backup manifest does not match the database.")
        found, table, complete = {}, None, False
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for raw in fh:
                digest.update(raw)
                line = raw.decode("utf-8").rstrip("\n")
                if line.startswith("-- Table `"):
                    table = line[len("-- Table `"):line.index("`", len("-- Table `"))]
                    found[table] = 0
                elif line.startswith("(") and table is not None:
                    found[table] += 1
                elif line == END_MARKER:
                    complete = True
        if not complete:
            raise BackupError("The backup file is incomplete.")
        if found != manifest["tables"]:
            missing = {t: (manifest["tables"].get(t), found.get(t))
                       for t in set(found) | set(manifest["tables"])
                       if found.get(t) != manifest["tables"].get(t)}
            raise BackupError(f"The backup is missing rows: {missing}")
    except BackupError:
        raise
    except (OSError, ValueError, KeyError) as exc:
        raise BackupError(f"The backup could not be verified: {exc}") from exc
    return {"sha256": digest.hexdigest(), "size": os.path.getsize(path),
            "tables": len(manifest["tables"]), "rows": manifest["rows"]}


def restore_backup(path, tables=None):
    """Replace the data of the tables in the backup with the backup's rows, in
    one transaction. Tables and their structure are left as they are.

    ``tables`` limits the restore to those tables (for example only the
    business tables, keeping today's accounts and activity history); the
    other tables in the file are skipped. Returns {table: rows restored}.
    """
    verify_backup(path)
    manifest = read_manifest(path)
    wanted = set(manifest["tables"]) if tables is None else set(tables)
    missing = wanted - set(manifest["tables"])
    if missing:
        raise BackupError(f"The backup has no table {', '.join(sorted(missing))}.")
    conn = _connect()
    conn.autocommit(False)
    try:
        with conn.cursor() as cur, open(path, encoding="utf-8", newline="\n") as fh:
            statement, table = [], None
            for line in fh:
                line = line.rstrip("\n")
                if not statement and line.startswith("-- Table `"):
                    table = line[len("-- Table `"):line.index("`", len("-- Table `"))]
                    continue
                if not statement and (not line or line.startswith("--")):
                    continue
                statement.append(line)
                if line.endswith(";"):
                    sql = "\n".join(statement)
                    statement = []
                    # SET statements (no table) always run; table data only if wanted.
                    if sql.startswith("SET ") or table in wanted:
                        cur.execute(sql)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {t: manifest["tables"][t] for t in manifest["tables"] if t in wanted}


# --- The reset ----------------------------------------------------------------------------
def reset_business_data(admin_id, delete_accounts=False):
    """Delete all business data (and, if asked, the business accounts) in one
    transaction. Returns {"tables": {table: rows deleted}, "accounts": n}."""
    tables = business_tables()
    deleted = {}
    with transaction():
        # One reset at a time.
        query_one("SELECT id FROM users WHERE id = %s FOR UPDATE", (admin_id,))
        for table in tables:
            affected, _ = execute(f"DELETE FROM `{table}`")
            deleted[table] = affected
        accounts = 0
        if delete_accounts:
            accounts, _ = execute("DELETE FROM users WHERE role <> %s", (ROLE_ADMIN,))
        rows = sum(deleted.values())
        log_activity(admin_id, ACTION_DATA_RESET,
                     f"{rows} business records in {len(tables)} tables deleted"
                     + (f", {accounts} business accounts removed" if delete_accounts else ""))
    # Fresh numbering for the emptied business tables (after the commit, because
    # ALTER TABLE ends a transaction). Purely a counter; the structure is unchanged.
    # Best effort: the data is already deleted and committed here, so a database
    # that refuses this (an app user without ALTER, as in the cloud) must not make
    # the reset look failed or rolled back.
    try:
        for table in tables:
            if not query_one(f"SELECT 1 AS x FROM `{table}` LIMIT 1"):
                execute(f"ALTER TABLE `{table}` AUTO_INCREMENT = 1")
    except pymysql.err.MySQLError as exc:
        current_app.logger.warning("Business data reset: numbering not restarted (%s)", exc)
    return {"tables": deleted, "accounts": accounts, "rows": sum(deleted.values())}


# --- Pages --------------------------------------------------------------------------------
def _state():
    """The reset in progress in this session, if it is still valid."""
    state = session.get("data_reset")
    if not state or time.time() - state.get("started", 0) > TOKEN_LIFETIME:
        session.pop("data_reset", None)
        return None
    return state


def _start(backup=None):
    session["data_reset"] = {"token": secrets.token_urlsafe(24), "started": time.time(),
                             "backup": backup}


def _overview():
    tables = business_tables()
    counts = table_counts(tables)
    return {"business": counts, "business_rows": sum(counts.values()),
            "accounts": account_counts(), "system_tables": SYSTEM_TABLES}


@data_reset_bp.route("")
@role_required(ROLE_ADMIN)
def index():
    session.pop("data_reset", None)  # always start from the backup question
    return render_template("admin/reset_start.html", **_overview())


@data_reset_bp.route("/cancel", methods=["POST"])
@role_required(ROLE_ADMIN)
def cancel():
    session.pop("data_reset", None)
    flash("Reset cancelled. No data was deleted or changed.", "info")
    return redirect(url_for("dashboards.admin_dashboard"))


@data_reset_bp.route("/backup", methods=["POST"])
@role_required(ROLE_ADMIN)
def backup():
    session.pop("data_reset", None)
    try:
        info = create_backup()
    except BackupError as exc:
        current_app.logger.exception("Backup before data reset failed")
        flash(f"{exc.args[0]} The reset has been stopped and no data was deleted.", "danger")
        return render_template("admin/reset_start.html", backup_failed=True, **_overview()), 500
    _start({"filename": info["filename"], "sha256": info["sha256"], "size": info["size"],
            "tables": info["tables"], "rows": info["rows"]})
    flash(f"Backup created and verified: {info['filename']} ({info['rows']} rows from "
          f"{info['tables']} tables). Download it before you continue.", "success")
    return redirect(url_for("data_reset.confirm"))


@data_reset_bp.route("/skip-backup", methods=["POST"])
@role_required(ROLE_ADMIN)
def skip_backup():
    if current_app.config.get("RESET_REQUIRE_BACKUP_DOWNLOAD"):
        flash("On this server a reset needs a backup that you have downloaded. "
              "Nothing was deleted.", "warning")
        return redirect(url_for("data_reset.index"))
    _start(None)
    return redirect(url_for("data_reset.confirm"))


@data_reset_bp.route("/confirm")
@role_required(ROLE_ADMIN)
def confirm():
    state = _state()
    if state is None:
        flash("Start the reset again: answer the backup question first.", "warning")
        return redirect(url_for("data_reset.index"))
    return render_template("admin/reset_confirm.html", state=state, **_overview())


@data_reset_bp.route("/execute", methods=["POST"])
@role_required(ROLE_ADMIN)
def run():
    state = _state()
    token = request.form.get("token", "")
    if state is None or not secrets.compare_digest(token, state["token"]):
        flash("This reset confirmation is no longer valid. Nothing was deleted; please "
              "start again.", "danger")
        return redirect(url_for("data_reset.index"))
    if current_app.config.get("RESET_REQUIRE_BACKUP_DOWNLOAD") and not (
            state["backup"] and state["backup"].get("downloaded")):
        flash("Download the backup before you confirm the reset (on this server a copy "
              "kept only on the server can be lost). Nothing was deleted.", "warning")
        return redirect(url_for("data_reset.confirm"))
    if state["backup"]:
        # The backup chosen at step 1 must still be there and intact.
        path = os.path.join(backup_dir(), state["backup"]["filename"])
        try:
            check = verify_backup(path)
        except BackupError as exc:
            session.pop("data_reset", None)
            flash(f"{exc.args[0]} The reset has been stopped and no data was deleted.",
                  "danger")
            return redirect(url_for("data_reset.index"))
        if check["sha256"] != state["backup"]["sha256"]:
            session.pop("data_reset", None)
            flash("The backup file has changed since it was verified. The reset has been "
                  "stopped and no data was deleted.", "danger")
            return redirect(url_for("data_reset.index"))
    session.pop("data_reset", None)  # a confirmation can be used once
    delete_accounts = request.form.get("delete_accounts") == "yes"
    try:
        result = reset_business_data(current_user.id, delete_accounts)
    except Exception:  # noqa: BLE001 - the transaction was rolled back
        current_app.logger.exception("Business data reset failed")
        flash("The reset failed and was rolled back. No data was deleted.", "danger")
        return redirect(url_for("data_reset.index"))
    flash(f"Business data reset complete: {result['rows']} records deleted"
          + (f" and {result['accounts']} business accounts removed" if delete_accounts else "")
          + ". CoatWise is ready for fresh data.", "success")
    return render_template("admin/reset_done.html", result=result, backup=state["backup"],
                           delete_accounts=delete_accounts, accounts=account_counts())


@data_reset_bp.route("/backups/<filename>")
@role_required(ROLE_ADMIN)
def download(filename):
    if not BACKUP_NAME.match(filename):
        abort(404)
    response = send_from_directory(backup_dir(), filename, as_attachment=True,
                                   mimetype="application/sql")
    state = _state()
    if state and state["backup"] and state["backup"]["filename"] == filename:
        # Remember (in the signed session) that this reset's backup was downloaded.
        state["backup"]["downloaded"] = True
        session["data_reset"] = state
    return response

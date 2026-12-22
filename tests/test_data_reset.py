"""Business Data Reset (Admin): backup question, final confirmation, a
data-only reset in one transaction, and a verified, restorable backup.
Run with:  python -m pytest -v tests/test_data_reset.py"""
import os
import re

import pytest

from database import db
from modules import data_reset, demo_data
from tests.conftest import ADMIN_EMAIL, PASSWORD
from tests.test_phase3 import _sign_in, maker  # noqa: F401  (fixture)
from tests.test_phase6 import line, place, stocked

QUESTION = ("Would you like to take a backup of your existing business data before "
            "resetting?")
WARNING = ("WARNING: You are about to permanently delete all existing business data from "
           "CoatWise. This action cannot be undone. Are you sure you want to continue?")
BUSINESS_TABLES = {
    "digital_product_passports", "dispatch_items", "dispatches", "distributor_stock",
    "distributor_stock_movements", "finished_goods_inventory", "formulation_items",
    "formulations", "inventory_transactions", "order_allocations", "order_items",
    "order_status_history", "orders", "production_batches", "production_consumption",
    "production_costs", "production_events", "production_expenses", "products",
    "quality_parameters", "quality_test_results", "quality_tests", "raw_materials",
    # Payments and return requests (added with the payment and return features).
    "payments", "return_requests", "return_request_events",
    # Notification centre, product reviews and support tickets.
    "notifications", "product_reviews", "review_reports", "support_tickets", "support_messages",
    # Paint packaging runs and dealer receivables.
    "packaging_runs", "packaging_run_items", "receivables", "receivable_payments",
    # Refunds for returned paint.
    "refunds", "refund_events",
    # Operating expenses (Profit & Loss): defaults and weekly/monthly entries.
    "operating_expenses", "operating_expense_entries",
    # Uploaded return photos and support attachments, when kept in the database.
    "stored_files",
}
ROUTES = [("get", "/admin/reset-data"), ("post", "/admin/reset-data/backup"),
          ("post", "/admin/reset-data/skip-backup"), ("get", "/admin/reset-data/confirm"),
          ("post", "/admin/reset-data/execute"), ("post", "/admin/reset-data/cancel"),
          ("get", "/admin/reset-data/backups/coatwise-backup-20260101-000000.sql")]


# --- Fixtures and helpers -------------------------------------------------------------------
@pytest.fixture()
def backups(app, tmp_path):
    folder = tmp_path / "backups"
    app.config["BACKUP_DIR"] = str(folder)
    return folder


@pytest.fixture()
def admin(app, actions, backups):
    actions.create_admin()
    client = app.test_client()
    assert actions.login(ADMIN_EMAIL, "ADMIN", client=client).status_code == 302
    return client


@pytest.fixture()
def seeded(app):
    """The complete demo business: products, production, quality, passports, orders..."""
    result = app.test_cli_runner().invoke(args=["seed-demo"])
    assert result.exit_code == 0, result.output


def counts(app, tables=None):
    with app.app_context():
        return data_reset.table_counts(tables)


def structure(app):
    """Every table's definition (without the AUTO_INCREMENT counter) and every foreign key."""
    with app.app_context():
        tables = {t: re.sub(r" AUTO_INCREMENT=\d+", "",
                            db.query_one(f"SHOW CREATE TABLE `{t}`")["Create Table"])
                  for t in data_reset.all_tables()}
        keys = db.query_all(
            "SELECT CONSTRAINT_NAME, TABLE_NAME, REFERENCED_TABLE_NAME, UPDATE_RULE, DELETE_RULE "
            "FROM information_schema.REFERENTIAL_CONSTRAINTS WHERE CONSTRAINT_SCHEMA = DATABASE() "
            "ORDER BY CONSTRAINT_NAME")
    return tables, list(keys)


def token(client):
    with client.session_transaction() as sess:
        return sess["data_reset"]["token"]


def execute(client, **form):
    return client.post("/admin/reset-data/execute", data={"token": token(client), **form})


def users(app):
    with app.app_context():
        return sorted((u["email"], u["role"]) for u in db.query_all("SELECT email, role FROM users"))


# --- Detection and access -------------------------------------------------------------------
def test_every_business_table_is_found_children_first(app):
    with app.app_context():
        ordered = data_reset.business_tables()
        assert set(ordered) == BUSINESS_TABLES
        assert not set(data_reset.SYSTEM_TABLES) & set(ordered)
        position = {t: i for i, t in enumerate(ordered)}
        for fk in db.query_all(
                "SELECT TABLE_NAME AS child, REFERENCED_TABLE_NAME AS parent "
                "FROM information_schema.KEY_COLUMN_USAGE WHERE TABLE_SCHEMA = DATABASE() "
                "AND REFERENCED_TABLE_NAME IS NOT NULL"):
            if fk["child"] in position and fk["parent"] in position:
                assert position[fk["child"]] < position[fk["parent"]], fk


def test_only_the_admin_can_reach_the_reset(app, client, actions, maker, backups):
    for method, path in ROUTES:
        assert getattr(client, method)(path).status_code == 403, path
    anonymous = app.test_client()
    for method, path in ROUTES:
        response = getattr(anonymous, method)(path)
        assert response.status_code == 302 and "/login" in response.location, path
    assert not backups.exists() or not os.listdir(backups)


def test_admin_sees_the_question_the_three_options_and_the_sidebar_link(admin, seeded):
    html = admin.get("/admin/reset-data").get_data(as_text=True)
    assert QUESTION in html
    for option in ("YES – Take Backup", "NO – Continue Without Backup", "CANCEL"):
        assert option in html
    assert "cannot be recovered" in html
    assert "Reset Business Data" in admin.get("/dashboard/admin").get_data(as_text=True)


# --- Cancel ---------------------------------------------------------------------------------
def test_cancel_deletes_and_changes_nothing(app, admin, seeded, backups):
    before, people = counts(app), users(app)
    response = admin.post("/admin/reset-data/cancel", follow_redirects=True)
    assert "No data was deleted or changed" in response.get_data(as_text=True)
    # Cancelled on the confirmation step: the confirmation can no longer be used.
    admin.post("/admin/reset-data/skip-backup")
    stale = token(admin)
    admin.post("/admin/reset-data/cancel")
    assert admin.post("/admin/reset-data/execute", data={"token": stale}).status_code == 302
    assert counts(app) == before and users(app) == people
    assert not backups.exists() or not os.listdir(backups)


# --- YES: backup, confirm, reset, restore ---------------------------------------------------
def test_backup_then_reset_then_restore(app, admin, seeded, backups):
    before, people, shape = counts(app), users(app), structure(app)
    business_before = {t: before[t] for t in BUSINESS_TABLES}
    # The demo fills every table except online payments, return requests, reviews and
    # support tickets, which need a real test payment or a user's own request.
    optional = {"payments", "return_requests", "return_request_events", "product_reviews",
                "review_reports", "support_tickets", "support_messages",
                # Filled only by packing a batch or delivering an order, not by the demo.
                "packaging_runs", "packaging_run_items", "receivables", "receivable_payments",
                # Refunds need an inspected return.
                "refunds", "refund_events",
                # Empty until the manufacturer enters their own (defaults apply);
                # batch expenses are no longer entered.
                "operating_expenses", "operating_expense_entries", "production_expenses",
                # Uploaded files are kept on disk unless FILE_STORAGE is "database".
                "stored_files"}
    assert all(v for t, v in business_before.items() if t not in optional), business_before

    response = admin.post("/admin/reset-data/backup")
    assert response.status_code == 302 and response.location.endswith("/admin/reset-data/confirm")
    files = os.listdir(backups)
    assert len(files) == 1 and data_reset.BACKUP_NAME.match(files[0])
    path = str(backups / files[0])
    with app.app_context():
        assert data_reset.verify_backup(path)["rows"] == sum(before.values())
    assert counts(app) == before  # a backup changes nothing

    page = admin.get("/admin/reset-data/confirm").get_data(as_text=True)
    assert WARNING in page and "CONFIRM RESET" in page and "CANCEL" in page
    assert "Backup created and verified" in page and files[0] in page
    download = admin.get(f"/admin/reset-data/backups/{files[0]}")
    assert download.status_code == 200
    assert "attachment" in download.headers["Content-Disposition"]
    with open(path, "rb") as fh:
        assert download.data == fh.read()
    download.close()
    assert admin.get("/admin/reset-data/backups/..%2F.env").status_code == 404

    done = execute(admin)
    html = done.get_data(as_text=True)
    assert done.status_code == 200 and "Business data reset complete" in html

    after = counts(app)
    assert all(after[t] == 0 for t in BUSINESS_TABLES), after
    assert users(app) == people  # accounts kept
    assert after["activity_log"] == before["activity_log"] + 1
    assert structure(app) == shape  # tables, columns, keys and relationships unchanged
    with app.app_context():
        entry = db.query_one("SELECT * FROM activity_log WHERE action = 'DATA_RESET'")
        assert entry and str(sum(business_before.values())) in entry["detail"]
    # The confirmation was used up.
    assert admin.post("/admin/reset-data/execute", data={"token": "x"}).status_code == 302

    # The backup brings everything back exactly.
    with app.app_context():
        data_reset.restore_backup(path)
    assert counts(app) == before and users(app) == people
    assert structure(app) == shape


def test_restore_command_asks_first(app, admin, seeded, backups):
    admin.post("/admin/reset-data/backup")
    path = str(backups / os.listdir(backups)[0])
    before = counts(app)
    execute(admin)
    runner = app.test_cli_runner()
    refused = runner.invoke(args=["restore-backup", path], input="n\n")
    assert refused.exit_code != 0 and counts(app)["orders"] == 0
    result = runner.invoke(args=["restore-backup", path, "--yes"])
    assert result.exit_code == 0, result.output
    assert counts(app) == before


def test_a_failed_backup_stops_the_reset(app, admin, seeded, tmp_path):
    before = counts(app)
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x")
    app.config["BACKUP_DIR"] = str(blocker)  # the backup cannot be written here
    response = admin.post("/admin/reset-data/backup")
    html = response.get_data(as_text=True)
    assert response.status_code == 500
    assert "backup could not be written" in html and "no data was deleted" in html
    with admin.session_transaction() as sess:
        assert "data_reset" not in sess
    assert admin.get("/admin/reset-data/confirm").status_code == 302
    assert admin.post("/admin/reset-data/execute", data={"token": ""}).status_code == 302
    assert counts(app) == before


def test_a_backup_that_fails_verification_stops_the_reset(app, admin, seeded, backups,
                                                          monkeypatch):
    before = counts(app)

    def corrupt(path, expected=None):
        raise data_reset.BackupError("The backup is missing rows.")

    monkeypatch.setattr(data_reset, "verify_backup", corrupt)
    assert admin.post("/admin/reset-data/backup").status_code == 500
    with admin.session_transaction() as sess:
        assert "data_reset" not in sess
    assert counts(app) == before


def test_a_backup_changed_after_verification_stops_the_reset(app, admin, seeded, backups):
    before = counts(app)
    admin.post("/admin/reset-data/backup")
    path = backups / os.listdir(backups)[0]
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("-- tampered\n")
    response = execute(admin)
    assert response.status_code == 302
    assert counts(app) == before


# --- NO: continue without a backup ----------------------------------------------------------
def test_reset_without_backup_can_also_delete_business_accounts(app, admin, actions, seeded,
                                                                backups):
    admin.post("/admin/reset-data/skip-backup")
    page = admin.get("/admin/reset-data/confirm").get_data(as_text=True)
    assert WARNING in page and "No backup was taken" in page and "cannot be recovered" in page

    response = execute(admin, delete_accounts="yes")
    assert response.status_code == 200
    assert "3 business accounts removed" in response.get_data(as_text=True)
    assert not backups.exists() or not os.listdir(backups)
    after = counts(app)
    assert all(after[t] == 0 for t in BUSINESS_TABLES)
    assert users(app) == [(ADMIN_EMAIL, "ADMIN")]
    with app.app_context():
        # Activity of the deleted accounts went with them; the admin's own history stays.
        assert db.query_one("SELECT COUNT(*) AS n FROM activity_log WHERE user_id NOT IN "
                            "(SELECT id FROM users)")["n"] == 0
        assert db.query_one("SELECT COUNT(*) AS n FROM activity_log WHERE action = 'DATA_RESET'")["n"] == 1

    # The administrator can still sign in, and the deleted demo accounts cannot.
    fresh = app.test_client()
    assert actions.login(ADMIN_EMAIL, "ADMIN", client=fresh).status_code == 302
    assert fresh.get("/admin/users").status_code == 200
    gone = app.test_client()
    demo = demo_data.DEMO_USERS["MANUFACTURER"]["email"]
    assert actions.login(demo, "MANUFACTURER", password=demo_data.DEMO_PASSWORD,
                         client=gone).status_code != 302


def test_an_invalid_or_expired_confirmation_deletes_nothing(app, admin, seeded, monkeypatch):
    before = counts(app)
    assert admin.post("/admin/reset-data/execute", data={"token": "guess"}).status_code == 302
    admin.post("/admin/reset-data/skip-backup")
    assert admin.post("/admin/reset-data/execute", data={"token": "guess"}).status_code == 302
    admin.post("/admin/reset-data/skip-backup")
    real = token(admin)
    started = __import__("time").time()
    monkeypatch.setattr(data_reset.time, "time", lambda: started + data_reset.TOKEN_LIFETIME + 5)
    assert admin.post("/admin/reset-data/execute", data={"token": real}).status_code == 302
    assert counts(app) == before


def test_the_reset_is_all_or_nothing(app, admin, seeded, monkeypatch):
    before = counts(app)
    with app.app_context():
        ordered = data_reset.business_tables()
    # Parents before children: the delete fails part-way on a foreign key.
    monkeypatch.setattr(data_reset, "business_tables", lambda: list(reversed(ordered)))
    admin.post("/admin/reset-data/skip-backup")
    response = execute(admin)
    assert response.status_code == 302
    assert "rolled back" in admin.get("/admin/reset-data").get_data(as_text=True)
    assert counts(app) == before
    with app.app_context():
        assert not db.query_one("SELECT id FROM activity_log WHERE action = 'DATA_RESET'")


# --- After the reset ------------------------------------------------------------------------
def test_new_business_data_can_be_entered_after_the_reset(app, client, actions, maker, admin):
    stocked(client)  # old data of the manufacturer
    admin.post("/admin/reset-data/skip-backup")
    assert execute(admin).status_code == 200
    with app.app_context():
        assert all(n == 0 for n in data_reset.table_counts(sorted(BUSINESS_TABLES)).values())

    # The manufacturer (kept) is still signed in and records new data from scratch.
    assert client.get("/manufacturer/products").status_code == 200
    product, _, batch = stocked(client)
    assert product["id"] == 1  # numbering starts again
    distributor = app.test_client()
    _sign_in(actions, "DISTRIBUTOR", "distributor@example.com", client=distributor)
    order = place(distributor, maker["id"], [line(product, "20 L", 2)])
    assert order["order_number"].endswith("-00001")

    # Reports show only the new data.
    stats = admin.get("/api/orders/stats").get_json()["data"]
    assert stats["total"] == 1
    with app.app_context():
        assert db.query_one("SELECT COUNT(*) AS n FROM production_batches")["n"] == 1
    for path in ("/dashboard/admin", "/admin/orders", "/admin/manufacturing",
                 "/admin/quality"):
        assert admin.get(path).status_code in (200, 302), path
    assert client.get("/dashboard/manufacturer").status_code == 200


def test_business_only_restore_keeps_todays_accounts_and_history(app, admin, seeded, backups):
    before = counts(app)
    admin.post("/admin/reset-data/backup")
    path = str(backups / os.listdir(backups)[0])
    execute(admin)
    demo = demo_data.DEMO_USERS["DEALER"]["email"]
    with app.app_context():
        db.execute("UPDATE users SET account_status = 'INACTIVE' WHERE email = %s", (demo,))
    history = counts(app, ["activity_log"])["activity_log"]
    result = app.test_cli_runner().invoke(args=["restore-backup", path, "--business-only",
                                                "--yes"])
    assert result.exit_code == 0, result.output
    after = counts(app)
    assert all(after[t] == before[t] for t in BUSINESS_TABLES)
    assert after["activity_log"] == history  # the reset entry and later events stay
    with app.app_context():
        assert db.query_one("SELECT account_status FROM users WHERE email = %s",
                            (demo,))["account_status"] == "INACTIVE"

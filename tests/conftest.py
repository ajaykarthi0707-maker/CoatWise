"""Test fixtures.

The tests run against a real MySQL server, in a separate database
(``coatwise_test_db`` by default) that is created automatically and wiped
before every test. Connection settings come from the same .env file as the
application; override the database name with TEST_DB_NAME if you wish.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app  # noqa: E402
from database import db  # noqa: E402
from modules import authentication  # noqa: E402

TEST_DB_NAME = os.environ.get("TEST_DB_NAME", "coatwise_test_db")
PASSWORD = "Paint12345"
ADMIN_EMAIL = "admin@example.com"


@pytest.fixture()
def app():
    assert TEST_DB_NAME != "coatwise_db", "Refusing to run tests on the live database."
    app = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test-secret-key",
            "DB_NAME": TEST_DB_NAME,
            "WTF_CSRF_ENABLED": False,
            "MAIL_SERVER": "",
            "MAIL_PROVIDER": "smtp",
            "BREVO_API_KEY": "",
            "MAIL_SENDER_NAME": "CoatWise",
            "APP_BASE_URL": "",
        }
    )
    with app.app_context():
        db.init_db()
        db.execute("DELETE FROM login_attempts")
        # Dependent tables first: Phase 6 order allocations and distributor
        # stock RESTRICT the deletion of the finished goods lots they use,
        # Phase 5 tests and passports RESTRICT the
        # deletion of the batches and products they describe, Phase 4 records
        # RESTRICT the deletion of the batches, products and materials they
        # reference, and formulations and their ingredients RESTRICT the
        # deletion of products and materials.
        for table in (
            "distributor_stock_movements", "dispatch_items", "dispatches",
            "stored_files", "notifications", "review_reports", "product_reviews", "support_messages", "support_tickets",
    "payments", "refund_events", "refunds", "return_request_events", "return_requests",
            "receivable_payments", "receivables",
            "order_status_history", "order_allocations", "order_items", "orders",
            "distributor_stock",
            "digital_product_passports", "quality_test_results", "quality_tests",
            "quality_parameters",
            "packaging_run_items", "packaging_runs",
            "inventory_transactions", "finished_goods_inventory", "production_costs",
            "production_expenses", "production_events", "production_consumption",
            "production_batches",
            "formulation_items", "formulations", "products", "raw_materials",
        ):
            db.execute(f"DELETE FROM {table}")
        db.execute("DELETE FROM users")
    return app


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture(autouse=True)
def no_real_email(monkeypatch):
    """No test may ever send a real e-mail: real Brevo calls and SMTP
    connections fail. Tests that check sending replace these with fakes."""
    def blocked(*args, **kwargs):
        raise AssertionError("Real e-mail sending is blocked in tests.")

    monkeypatch.setattr(authentication, "_brevo_post", blocked)
    monkeypatch.setattr(authentication.smtplib, "SMTP", blocked)
    monkeypatch.setattr(authentication.smtplib, "SMTP_SSL", blocked)


@pytest.fixture()
def reset_links(monkeypatch):
    """Collect password-reset links instead of e-mailing them."""
    links = []
    monkeypatch.setattr(
        authentication, "send_reset_email", lambda row, url: links.append(url)
    )
    return links


class Actions:
    def __init__(self, app, client):
        self.app = app
        self.client = client

    def register(self, role="MANUFACTURER", email="maker@example.com", **overrides):
        data = {
            "full_name": "Asha Rao",
            "company_name": "ABC Paint Industries",
            "email": email,
            "phone": "+91 98765 43210",
            "company_address": "12 Industrial Estate, Pune",
            "password": PASSWORD,
            "confirm_password": PASSWORD,
            "role": role,
        }
        data.update(overrides)
        return self.client.post("/register", data=data, follow_redirects=True)

    def login(self, email, role, password=PASSWORD, client=None, **extra):
        data = {"email": email, "password": password, "role": role}
        data.update(extra)
        return (client or self.client).post("/login", data=data)

    def logout(self):
        return self.client.post("/logout", follow_redirects=True)

    def create_admin(self, email=ADMIN_EMAIL):
        result = self.app.test_cli_runner().invoke(
            args=[
                "create-admin",
                "--full-name", "Site Admin",
                "--email", email,
                "--phone", "9876543210",
                "--company-name", "CoatWise",
                "--company-address", "Head Office",
                "--password", PASSWORD,
            ]
        )
        assert result.exit_code == 0, result.output
        return result

    def user(self, email):
        with self.app.app_context():
            return db.query_one("SELECT * FROM users WHERE email = %s", (email,))

    def set_status(self, email, status):
        with self.app.app_context():
            db.execute(
                "UPDATE users SET account_status = %s WHERE email = %s", (status, email)
            )

    def approved_user(self, role, email):
        self.register(role=role, email=email)
        self.set_status(email, "APPROVED")
        return self.user(email)


@pytest.fixture()
def actions(app, client):
    return Actions(app, client)

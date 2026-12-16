"""Demo data (flask seed-demo / remove-demo): a complete sample business is
created for three separate demo accounts and removed again, without touching
any other account or record. Run with:  python -m pytest -v tests/test_demo_data.py"""
import pytest

from database import db
from modules import demo_data
from tests.test_phase3 import maker  # noqa: F401  (fixture)
from tests.test_phase5 import passed_passport


def counts(app):
    with app.app_context():
        return {t: db.query_one(f"SELECT COUNT(*) AS n FROM {t}")["n"] for t in (
            "users", "products", "raw_materials", "formulations", "production_batches",
            "quality_tests", "digital_product_passports", "inventory_transactions")}


def test_seed_and_remove_leave_other_records_untouched(app, client, maker):
    _, _, passport = passed_passport(client)  # an ordinary manufacturer's own data
    before = counts(app)

    result = app.test_cli_runner().invoke(args=["seed-demo"])
    assert result.exit_code == 0, result.output
    assert "demo.manufacturer@example.com" in result.output and demo_data.DEMO_PASSWORD in result.output
    with app.app_context():
        ids = demo_data.demo_user_ids()
        maker_id = ids["MANUFACTURER"]
        assert set(ids) == {"MANUFACTURER", "DISTRIBUTOR", "DEALER"}
        status = {r["status"]: r["n"] for r in db.query_all(
            "SELECT status, COUNT(*) AS n FROM production_batches WHERE manufacturer_id = %s "
            "GROUP BY status", (maker_id,))}
        # Stage 5: batches are created as Planned (no drafts).
        assert status == {"COMPLETED": 7, "IN_PROGRESS": 1, "PLANNED": 2, "CANCELLED": 1}
        quality = {r["status"]: r["n"] for r in db.query_all(
            "SELECT status, COUNT(*) AS n FROM quality_tests WHERE manufacturer_id = %s "
            "GROUP BY status", (maker_id,))}
        assert quality == {"PASSED": 4, "FAILED": 1, "IN_PROGRESS": 1}
        passports = [r["status"] for r in db.query_all(
            "SELECT status FROM digital_product_passports WHERE manufacturer_id = %s", (maker_id,))]
        assert sorted(passports) == ["ACTIVE", "ACTIVE", "ACTIVE", "REVOKED"]
        assert db.query_one("SELECT COUNT(*) AS n FROM products WHERE manufacturer_id = %s",
                            (maker_id,))["n"] == 6
        # Stage 3: raw material purchases in the movement history; low stock stays low.
        purchases = db.query_all(
            "SELECT m.material_code, t.quantity_change FROM inventory_transactions t "
            "JOIN raw_materials m ON m.id = t.raw_material_id "
            "WHERE t.manufacturer_id = %s AND t.movement_type = 'PURCHASE' ORDER BY t.id",
            (maker_id,))
        assert [(r["material_code"], int(r["quantity_change"])) for r in purchases] == [
            ("RM-TIO2", 500), ("RM-BIND", 800), ("RM-CACO3", 1000)]
        assert db.query_one("SELECT COUNT(*) AS n FROM raw_materials WHERE manufacturer_id = %s "
                            "AND current_stock <= minimum_stock AND minimum_stock > 0",
                            (maker_id,))["n"] == 2
        # Phase 6: orders between the demo accounts, in every state.
        order_status = {r["status"]: r["n"] for r in db.query_all(
            "SELECT status, COUNT(*) AS n FROM orders GROUP BY status")}
        # Stage 6: shipped orders stop at Dispatched (no separate "in transit" step).
        assert order_status == {"DELIVERED": 4, "DISPATCHED": 2, "STOCK_RESERVED": 1,
                                "PROCESSING": 1, "PENDING": 2, "REJECTED": 1, "CANCELLED": 1}
        stock = db.query_one("SELECT SUM(quantity_received) AS received, "
                             "SUM(quantity_available) AS free, SUM(quantity_reserved) AS committed "
                             "FROM distributor_stock WHERE distributor_id = %s",
                             (ids["DISTRIBUTOR"],))
        assert (stock["received"], stock["committed"]) == (32, 2)
        assert stock["free"] == 32 - 2 - (3 + 4 + 2 + 3)  # delivered or in transit to the dealer
        # Production is spread over several months, so the charts have a history.
        months = db.query_one("SELECT COUNT(DISTINCT DATE_FORMAT(completed_at, '%%Y-%%m')) AS n "
                              "FROM production_batches WHERE manufacturer_id = %s", (maker_id,))["n"]
        assert months >= 4

    again = app.test_cli_runner().invoke(args=["seed-demo"])
    assert again.exit_code != 0 and "already exist" in again.output

    # The demo accounts sign in with the published password.
    response = client.post("/login", data={"email": "demo.dealer@example.com",
                                           "password": demo_data.DEMO_PASSWORD, "role": "DEALER"})
    assert response.status_code == 302

    removed = app.test_cli_runner().invoke(args=["remove-demo"])
    assert removed.exit_code == 0 and "Removed 3 demo accounts" in removed.output
    assert counts(app) == before
    assert "There are no demo accounts" in app.test_cli_runner().invoke(args=["remove-demo"]).output
    with app.app_context():
        assert db.query_one("SELECT status FROM digital_product_passports WHERE passport_code = %s",
                            (passport["passport_code"],))["status"] == "ACTIVE"


@pytest.mark.parametrize("role", list(demo_data.DEMO_USERS))
def test_demo_accounts_are_clearly_marked(role):
    user = demo_data.DEMO_USERS[role]
    assert user["email"].startswith("demo.") and user["email"].endswith("@example.com")
    assert "(Demo)" in user["company_name"]

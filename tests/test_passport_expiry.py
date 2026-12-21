"""QR Paint Passport expiry dates.

Expiry date = manufacturing date (batch completion) + the product's shelf life.
A product can set its own shelf life; without one a sample default applies by
category (Primer / Distemper 12 months, Emulsion / Enamel 24 months). The
passport shows its batch's expiry date unless the manufacturer enters another.
"""
from datetime import date, timedelta

import pytest

from database import db
from modules import products as products_module
from tests.test_phase3 import _sign_in, maker, product_payload, rival  # noqa: F401  (fixtures)
from tests.test_phase4 import q1, run_batch, setup_recipe
from tests.test_phase5 import GOOD, issue, pack, standard_parameters, start_test, submit


# --- Helpers --------------------------------------------------------------------------
def set_shelf_life(client, product, months):
    response = client.put(f"/api/products/{product['id']}",
                          json=product_payload(shelf_life_months=months))
    assert response.status_code == 200, response.get_json()
    return response.get_json()["data"]


def passed_batch(client, months=None):
    """A completed batch whose quality test PASSED; optionally set the shelf life first."""
    params = standard_parameters(client)
    product, materials, formulation = setup_recipe(client)
    for material in materials.values():
        client.post("/api/inventory/adjustments", json={
            "raw_material_id": material["id"], "direction": "IN", "quantity": 1000,
            "reason": "Stock for expiry tests"})
    if months is not None:
        set_shelf_life(client, product, months)
    batch = run_batch(client, product, formulation, pack=False)
    test = start_test(client, batch)
    assert submit(client, test, params, GOOD)["data"]["status"] == "PASSED"
    pack(client, batch)
    return product, batch


def batch_row(app, batch):
    return q1(app, "SELECT completed_at, expiry_date FROM production_batches WHERE id = %s",
              (batch["id"],))


# =========================================================================================
# Shelf life rules
# =========================================================================================
@pytest.mark.parametrize("category, paint_type, name, months", [
    ("Interior Emulsion", "Water-based", "Premium White", 24),
    ("Exterior Emulsion", "Acrylic", "Weather Shield", 24),
    ("Enamel Paint", "Solvent-based", "Gloss Enamel", 24),
    ("Primer", "Water-based", "Wall Primer", 12),
    ("Acrylic Distemper", "Water-based", "Tractor", 12),
    ("Wood Finish", "Oil-based", "Teak Polish", 24),  # no match: BATCH_SHELF_LIFE_MONTHS
])
def test_default_shelf_life_by_category(app, category, paint_type, name, months):
    with app.app_context():
        product = {"category": category, "paint_type": paint_type, "product_name": name,
                   "shelf_life_months": None}
        assert products_module.shelf_life(product) == months


def test_own_shelf_life_wins_over_the_default(app):
    with app.app_context():
        assert products_module.shelf_life({"category": "Primer", "shelf_life_months": 36}) == 36


def test_config_default_applies_when_no_category_matches(app):
    app.config["BATCH_SHELF_LIFE_MONTHS"] = 18
    with app.app_context():
        assert products_module.shelf_life({"category": "Wood Finish"}) == 18


@pytest.mark.parametrize("start, months", [
    (date(2026, 1, 31), 1), (date(2024, 2, 29), 12), (date(2026, 12, 19), 24),
    (date(2026, 8, 31), 6), (date(2027, 3, 15), 12),
])
def test_add_months_matches_mysql(app, start, months):
    with app.app_context():
        mysql = db.query_one("SELECT CAST(DATE_ADD(%s, INTERVAL %s MONTH) AS DATE) AS d",
                             (start, months))["d"]
        assert products_module.add_months(start, months) == mysql


def test_product_shelf_life_is_saved_and_validated(client, maker):
    created = client.post("/api/products", json=product_payload(shelf_life_months=18))
    assert created.status_code == 201
    product = created.get_json()["data"]
    assert product["shelf_life_months"] == 18
    for bad in (0, 121, "abc", 1.5, True, -3):
        response = client.put(f"/api/products/{product['id']}",
                              json=product_payload(shelf_life_months=bad))
        assert response.status_code == 400, bad
        assert "shelf_life_months" in response.get_json()["error"]["fields"]
    # Empty means "use the category default".
    assert set_shelf_life(client, product, "")["shelf_life_months"] is None
    html = client.get(f"/manufacturer/products/{product['id']}").get_data(as_text=True)
    assert "Shelf Life" in html and "24 months" in html and "default for this category" in html


def test_product_form_saves_shelf_life(client, maker):
    form = product_payload(product_code="PRM-1", product_name="Wall Primer", category="Primer",
                           shelf_life_months="9")
    response = client.post("/manufacturer/products/new", data=form)
    assert response.status_code == 302
    product = [p for p in client.get("/api/products").get_json()["data"]
               if p["product_code"] == "PRM-1"][0]
    assert product["shelf_life_months"] == 9
    edit = client.get(f"/manufacturer/products/{product['id']}/edit").get_data(as_text=True)
    assert 'name="shelf_life_months"' in edit and 'value="9"' in edit


# =========================================================================================
# Production batches
# =========================================================================================
def test_completed_batch_uses_the_category_default(app, client, maker):
    _, batch = passed_batch(client)  # Interior Emulsion, no own value
    row = batch_row(app, batch)
    made = row["completed_at"].date()
    assert made == date.today()
    assert row["expiry_date"] == products_module.add_months(made, 24)


def test_completed_batch_uses_the_products_own_shelf_life(app, client, maker):
    _, batch = passed_batch(client, months=18)
    row = batch_row(app, batch)
    assert row["expiry_date"] == products_module.add_months(row["completed_at"].date(), 18)


def test_different_products_get_their_own_shelf_life(app, client, maker):
    product, first = passed_batch(client)
    formulation = client.get("/api/formulations").get_json()["data"][0]
    response = client.put(f"/api/products/{product['id']}",
                          json=product_payload(category="Primer", product_name="Wall Primer"))
    assert response.status_code == 200
    second = run_batch(client, product, formulation, pack=False)
    made = batch_row(app, second)["completed_at"].date()
    assert batch_row(app, first)["expiry_date"] == products_module.add_months(made, 24)
    assert batch_row(app, second)["expiry_date"] == products_module.add_months(made, 12)


# =========================================================================================
# QR Paint Passport
# =========================================================================================
def test_passport_shows_the_batch_expiry_date(app, client, maker):
    _, batch = passed_batch(client, months=30)
    passport = issue(client, batch)
    row = batch_row(app, batch)
    assert passport["manufacturing_date"] == row["completed_at"].date().isoformat()
    assert passport["expiry_date"] == row["expiry_date"].isoformat()
    assert row["expiry_date"] == products_module.add_months(row["completed_at"].date(), 30)

    expiry_text = row["expiry_date"].strftime("%d %b %Y")
    public = client.get(f"/verify/{passport['verify_token']}").get_data(as_text=True)
    assert expiry_text in public and "Not applicable" not in public
    manage = client.get(f"/manufacturer/passports/{passport['passport_code']}").get_data(as_text=True)
    assert expiry_text in manage and "Not applicable" not in manage


def test_passport_follows_a_changed_batch_expiry(app, client, maker):
    _, batch = passed_batch(client)
    new_expiry = date.today() + timedelta(days=400)
    client.post(f"/manufacturer/production/{batch['id']}/expiry",
                data={"expiry_date": new_expiry.isoformat()})
    assert issue(client, batch)["expiry_date"] == new_expiry.isoformat()


def test_a_date_entered_at_issue_still_wins(client, maker):
    _, batch = passed_batch(client)
    chosen = (date.today() + timedelta(days=200)).isoformat()
    assert issue(client, batch, expiry_date=chosen)["expiry_date"] == chosen


def test_batch_without_expiry_gets_one_from_the_shelf_life(app, client, maker):
    """Older batches may have no expiry date stored: it is worked out again."""
    _, batch = passed_batch(client, months=20)
    with app.app_context():
        db.execute("UPDATE production_batches SET expiry_date = NULL WHERE id = %s", (batch["id"],))
    passport = issue(client, batch)
    made = date.fromisoformat(passport["manufacturing_date"])
    assert passport["expiry_date"] == products_module.add_months(made, 20).isoformat()


def test_issue_page_lists_the_batch_expiry(app, client, maker):
    _, batch = passed_batch(client)
    html = client.get("/manufacturer/passports").get_data(as_text=True)
    assert batch_row(app, batch)["expiry_date"].strftime("%d %b %Y") in html
    assert "use the batch's expiry date" in html
    response = client.post("/manufacturer/passports/issue", data={"batch_id": batch["id"]})
    assert response.status_code == 302
    row = q1(app, "SELECT expiry_date FROM digital_product_passports WHERE batch_id = %s",
             (batch["id"],))
    assert row["expiry_date"] == batch_row(app, batch)["expiry_date"]


# =========================================================================================
# Upgrade of an existing database
# =========================================================================================
def test_upgrade_fills_missing_passport_expiry_only(app, client, maker):
    _, batch = passed_batch(client)
    old = issue(client, batch)
    code = old["passport_code"]
    sql = "SELECT * FROM digital_product_passports WHERE passport_code = %s"
    with app.app_context():
        # A passport issued before this change, with no expiry date.
        db.execute("UPDATE digital_product_passports SET expiry_date = NULL "
                   "WHERE passport_code = %s", (code,))
        before = db.query_one(sql, (code,))
        assert before["expiry_date"] is None
        # Simulate a database from before this change, then upgrade it.
        db.execute("ALTER TABLE products DROP COLUMN shelf_life_months")
        db.init_db()
        after = db.query_one(sql, (code,))
        assert after["expiry_date"] == batch_row(app, batch)["expiry_date"]
        # Nothing else on the passport changed (same QR token, same details).
        # (updated_at is set by MySQL itself when the row changes.)
        changed = ("expiry_date", "updated_at")
        assert {k: v for k, v in after.items() if k not in changed} == \
            {k: v for k, v in before.items() if k not in changed}
        # Running the upgrade again changes nothing.
        keep = date.today() + timedelta(days=500)
        db.execute("UPDATE digital_product_passports SET expiry_date = %s "
                   "WHERE passport_code = %s", (keep, code))
        db.init_db()
        assert db.query_one(sql, (code,))["expiry_date"] == keep
    assert client.get(f"/verify/{old['verify_token']}").status_code == 200

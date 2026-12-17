"""Simplification Stages 3 and 4 - raw material purchases, stock movements and
low-stock alerts; one current formulation per product, the material
calculation with its stock check, and the link from formulations to production.
Run with:  python -m pytest -v tests/test_stage3_4.py"""
import re
from decimal import Decimal

import pytest

from database import db
from tests.test_phase3 import (  # noqa: F401  (maker and rival are fixtures)
    create_formulation,
    create_material,
    create_product,
    example_recipe,
    maker,
    material_payload,
    rival,
)
from tests.test_phase4 import new_batch, qall, q1, run_batch, setup_recipe, start, stock


def purchase(client, material, expected=302, **data):
    body = {"quantity": "100", "supplier_name": "Kronos Chemicals", **data}
    response = client.post(f"/manufacturer/inventory/raw-materials/{material['id']}/purchase",
                           data=body)
    assert response.status_code == expected, response.get_data(as_text=True)[-600:]
    return response


def movements(app, material):
    return qall(app, "SELECT movement_type, quantity_change, balance_after, reason "
                     "FROM inventory_transactions WHERE raw_material_id = %s ORDER BY id",
                (material["id"],))


def edit_formulation(client, formulation, materials, name="Improved batch"):
    response = client.post(f"/manufacturer/formulations/{formulation['id']}/edit", data={
        "formulation_name": name, "batch_quantity": "100", "batch_unit": "L",
        "item_material": [materials["binder"]["id"], materials["tio2"]["id"]],
        "item_quantity": ["25", "10"], "item_unit": ["L", "kg"],
    })
    assert response.status_code == 302, response.get_data(as_text=True)[-600:]
    return int(response.headers["Location"].rsplit("/", 1)[1])


# =========================================================================================
# Stage 3 - purchases
# =========================================================================================
def test_recording_a_purchase_adds_stock_and_a_movement(app, client, maker):
    tio2 = create_material(client)  # 500 kg at 310.00
    response = purchase(client, tio2, quantity="120.5", unit_price="295.50",
                        supplier_name="Kronos Chemicals", reference="INV-1042")
    assert response.headers["Location"].endswith(f"/manufacturer/raw-materials/{tio2['id']}")

    assert stock(app, tio2) == Decimal("620.500")
    move = movements(app, tio2)[-1]
    assert move["movement_type"] == "PURCHASE"
    assert move["quantity_change"] == Decimal("120.500")
    assert move["balance_after"] == Decimal("620.500")
    assert move["reason"] == "Purchased from Kronos Chemicals at ₹295.50 per kg (ref. INV-1042)"
    # The price paid becomes the material's purchase price for costing production.
    assert q1(app, "SELECT unit_price FROM raw_materials WHERE id = %s",
              (tio2["id"],))["unit_price"] == Decimal("295.50")

    detail = client.get(f"/manufacturer/raw-materials/{tio2['id']}").get_data(as_text=True)
    assert "Purchase" in detail and "INV-1042" in detail


def test_a_purchase_without_a_price_keeps_the_purchase_price(app, client, maker):
    tio2 = create_material(client)
    purchase(client, tio2, quantity="10", unit_price="")
    assert q1(app, "SELECT unit_price FROM raw_materials WHERE id = %s",
              (tio2["id"],))["unit_price"] == Decimal("310.00")
    assert movements(app, tio2)[-1]["reason"] == "Purchased from Kronos Chemicals"


@pytest.mark.parametrize("data, field, message", [
    ({"quantity": "0"}, "quantity", "must be greater than zero"),
    ({"quantity": "-5"}, "quantity", ""),
    ({"quantity": "lots"}, "quantity", "must be a number"),
    ({"quantity": ""}, "quantity", "is required"),
    ({"supplier_name": ""}, "supplier_name", "Supplier is required."),
    ({"unit_price": "-1"}, "unit_price", ""),
    ({"reference": "x" * 61}, "reference", "at most 60 characters"),
])
def test_invalid_purchases_are_refused_and_change_nothing(app, client, maker, data, field, message):
    tio2 = create_material(client)
    before = len(movements(app, tio2))
    html = purchase(client, tio2, expected=400, **data).get_data(as_text=True)
    assert message in html
    assert stock(app, tio2) == Decimal("500.000")
    assert len(movements(app, tio2)) == before


def test_purchases_are_refused_for_inactive_or_other_manufacturers_materials(app, client, maker,
                                                                           rival):
    tio2 = create_material(client)
    client.post(f"/manufacturer/raw-materials/{tio2['id']}/status", data={"status": "INACTIVE"})
    html = purchase(client, tio2, expected=400).get_data(as_text=True)
    assert "is inactive" in html
    assert stock(app, tio2) == Decimal("500.000")

    other, _ = rival
    assert purchase(other, tio2, expected=404)
    assert other.get(f"/manufacturer/inventory/raw-materials/{tio2['id']}/purchase").status_code == 404


def test_the_edit_form_never_overwrites_stock_changed_meanwhile(app, client, maker):
    tio2 = create_material(client)
    form = client.get(f"/manufacturer/raw-materials/{tio2['id']}/edit").get_data(as_text=True)
    assert 'name="current_stock"' not in form and 'name="opening_stock"' not in form
    assert "Record purchase" in form

    # Stock changes after the form was opened (here: a removal adjustment)...
    client.post(f"/manufacturer/inventory/raw-materials/{tio2['id']}/adjust",
                data={"direction": "OUT", "quantity": "30", "reason": "Damaged bags"})
    # ...and a stale stock figure in the submitted form is ignored.
    response = client.post(f"/manufacturer/raw-materials/{tio2['id']}/edit",
                           data=material_payload(current_stock="500", minimum_stock="60"))
    assert response.status_code == 302
    row = q1(app, "SELECT current_stock, opening_stock, minimum_stock FROM raw_materials "
                  "WHERE id = %s", (tio2["id"],))
    assert row["current_stock"] == Decimal("470.000")
    assert row["opening_stock"] == Decimal("500.000")
    assert row["minimum_stock"] == Decimal("60.000")
    assert [m["movement_type"] for m in movements(app, tio2)] == ["OPENING", "ADJUSTMENT_OUT"]


def test_adding_a_material_through_the_page_records_its_opening_stock(app, client, maker):
    response = client.post("/manufacturer/raw-materials/new",
                           data=material_payload(opening_stock="75"))
    assert response.status_code == 302
    material = q1(app, "SELECT id, current_stock FROM raw_materials WHERE material_code = 'RM-TIO2'")
    assert material["current_stock"] == Decimal("75.000")
    assert [(m["movement_type"], m["balance_after"]) for m in movements(app, material)] == [
        ("OPENING", Decimal("75.000"))]


def test_movement_history_covers_purchases_consumption_and_adjustments(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    binder = materials["binder"]
    purchase(client, binder, quantity="200", supplier_name="Asian Resins")
    run_batch(client, product, formulation)  # uses 20 L of binder
    client.post(f"/manufacturer/inventory/raw-materials/{binder['id']}/adjust",
                data={"direction": "OUT", "quantity": "5", "reason": "Spillage"})

    rows = movements(app, binder)
    assert [(r["movement_type"], r["quantity_change"], r["balance_after"]) for r in rows] == [
        ("OPENING", Decimal("800.000"), Decimal("800.000")),
        ("PURCHASE", Decimal("200.000"), Decimal("1000.000")),
        ("PRODUCTION_CONSUMPTION", Decimal("-20.000"), Decimal("980.000")),
        ("ADJUSTMENT_OUT", Decimal("-5.000"), Decimal("975.000")),
    ]
    assert stock(app, binder) == Decimal("975.000")

    page = client.get("/manufacturer/inventory/movements?type=PURCHASE").get_data(as_text=True)
    assert "Purchased from Asian Resins" in page and "Spillage" not in page
    page = client.get(f"/manufacturer/inventory/movements?material_id={binder['id']}").get_data(
        as_text=True)
    for label in ("Purchase", "Used in production", "Adjustment (removed)", "Opening stock"):
        assert label in page, label


def test_low_stock_alerts_appear_and_clear_after_a_purchase(app, client, maker):
    low = create_material(client, material_code="RM-LOW", material_name="Zinc Oxide",
                          opening_stock="8", minimum_stock="10")
    create_material(client, material_code="RM-OK", material_name="Talc",
                    opening_stock="80", minimum_stock="10")

    page = client.get("/manufacturer/inventory/raw-materials").get_data(as_text=True)
    assert "1 raw material is at or below the minimum stock level." in page
    detail = client.get(f"/manufacturer/raw-materials/{low['id']}").get_data(as_text=True)
    assert "Stock is at or below the minimum level of 10 kg." in detail
    dashboard = client.get("/dashboard/manufacturer").get_data(as_text=True)
    assert "Low stock:" in dashboard and "Zinc Oxide" in dashboard

    purchase(client, low, quantity="50")
    page = client.get("/manufacturer/inventory/raw-materials").get_data(as_text=True)
    assert "at or below the minimum stock level" not in page
    assert "Low stock:" not in client.get("/dashboard/manufacturer").get_data(as_text=True)


def test_raw_materials_can_be_deleted_only_when_no_formulation_uses_them(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    spare = create_material(client, material_code="RM-SPARE", material_name="Spare Pigment")
    response = client.post(f"/manufacturer/raw-materials/{materials['binder']['id']}/delete",
                           follow_redirects=True)
    assert "cannot be deleted" in response.get_data(as_text=True)
    assert client.post(f"/manufacturer/raw-materials/{spare['id']}/delete").status_code == 302
    assert q1(app, "SELECT COUNT(*) AS n FROM raw_materials WHERE id = %s", (spare["id"],))["n"] == 0


def test_inventory_has_three_tabs_and_material_pages_link_the_stock_actions(app, client, maker):
    tio2 = create_material(client)
    page = client.get("/manufacturer/inventory/raw-materials").get_data(as_text=True)
    tabs = page.split('aria-label="Inventory sections"')[1].split("</nav>")[0]
    assert re.findall(r'href="([^"]+)"', tabs) == [
        "/manufacturer/inventory/raw-materials", "/manufacturer/inventory/finished-goods",
        "/manufacturer/inventory/movements"]
    assert f'/manufacturer/inventory/raw-materials/{tio2["id"]}/purchase' in page

    detail = client.get(f"/manufacturer/raw-materials/{tio2['id']}").get_data(as_text=True)
    for text in ("Record purchase", "Adjust stock", "Recent stock movements", "Opening stock"):
        assert text in detail, text


def test_reports_count_purchases_as_stock_received(app, client, maker):
    tio2 = create_material(client)  # 500 kg opening stock
    purchase(client, tio2, quantity="40")
    data = client.get("/api/reports?period=all").get_json()["data"]
    section = next(s for s in data["sections"] if s["id"] == "raw-materials")
    received = next(k for k in section["kpis"] if k["label"] == "Stock Received")
    assert received["value"] == "540 kg"


def test_the_upgrade_adds_the_purchase_type_to_an_older_database(app):
    with app.app_context():
        db.execute("ALTER TABLE inventory_transactions MODIFY movement_type ENUM('OPENING', "
                   "'STOCK_EDIT', 'ADJUSTMENT_IN', 'ADJUSTMENT_OUT', 'PRODUCTION_CONSUMPTION', "
                   "'PRODUCTION_OUTPUT', 'RESERVATION', 'RESERVATION_RELEASE', 'DISPATCH') NOT NULL")
        db.init_db()
        db.init_db()  # running it again changes nothing
        column = db.query_one(
            "SELECT COLUMN_TYPE AS t FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME = 'inventory_transactions' AND COLUMN_NAME = 'movement_type'")
    # The upgrade adds PURCHASE (Stage 3) and RETURN (return requests).
    assert column["t"].endswith(",'DISPATCH','PURCHASE','RETURN')")


# =========================================================================================
# Stage 4 - products and formulations
# =========================================================================================
def test_the_formulation_list_shows_one_current_recipe_per_product(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    other = create_product(client, product_code="EXT-1", product_name="Weather Shield")
    create_formulation(client, other["id"], [{"raw_material_id": materials["water"]["id"],
                                              "quantity": 10, "unit": "L"}],
                       formulation_name="Shield base")
    new_id = edit_formulation(client, formulation, materials)

    page = client.get("/manufacturer/formulations").get_data(as_text=True)
    listed = re.findall(r'href="/manufacturer/formulations/(\d+)/edit"', page)
    assert sorted(int(i) for i in listed) == sorted([new_id, q1(
        app, "SELECT id FROM formulations WHERE formulation_name = 'Shield base'")["id"]])
    assert "Improved batch" in page and "Standard batch" not in page
    assert "Version" not in page

    # The earlier recipe is kept (batches may refer to it) and explains where the current one is.
    old = client.get(f"/manufacturer/formulations/{formulation['id']}").get_data(as_text=True)
    assert "This is an earlier recipe of Premium Interior Emulsion" in old
    assert f'href="/manufacturer/formulations/{new_id}"' in old
    assert f"/manufacturer/formulations/{formulation['id']}/edit" not in old
    rows = qall(app, "SELECT status FROM formulations WHERE product_id = %s ORDER BY version_number",
                (product["id"],))
    assert [r["status"] for r in rows] == ["INACTIVE", "ACTIVE"]


def test_editing_a_formulation_keeps_the_recipe_of_batches_already_made(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    batch = run_batch(client, product, formulation)
    response = client.post(f"/manufacturer/formulations/{formulation['id']}/edit", data={
        "formulation_name": "Improved batch", "batch_quantity": "100", "batch_unit": "L",
        "item_material": [materials["binder"]["id"]], "item_quantity": ["30"], "item_unit": ["L"],
    }, follow_redirects=True)
    html = response.get_data(as_text=True)
    assert "Formulation Improved batch has been updated." in html and "version" not in html.lower()
    assert q1(app, "SELECT formulation_id FROM production_batches WHERE id = %s",
              (batch["id"],))["formulation_id"] == formulation["id"]
    assert len(qall(app, "SELECT id FROM formulation_items WHERE formulation_id = %s",
                    (formulation["id"],))) == 5


def test_creating_a_formulation_for_a_product_that_has_one_replaces_it(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    form = client.get("/manufacturer/formulations/new").get_data(as_text=True)
    assert "has a formulation (this one replaces it)" in form
    response = client.post("/manufacturer/formulations/new", data={
        "product_id": product["id"], "formulation_name": "Low VOC batch", "batch_quantity": "50",
        "batch_unit": "L", "item_material": [materials["binder"]["id"]], "item_quantity": ["12"],
        "item_unit": ["L"]}, follow_redirects=True)
    assert "replaces Standard batch as the recipe of Premium Interior Emulsion" in response.get_data(
        as_text=True)
    page = client.get("/manufacturer/formulations").get_data(as_text=True)
    assert "Low VOC batch" in page and "Standard batch" not in page
    detail = client.get(f"/manufacturer/products/{product['id']}").get_data(as_text=True)
    assert "Low VOC batch" in detail and "Standard batch" not in detail


def test_product_pages_show_the_current_formulation_or_a_create_link(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    bare = create_product(client, product_code="EXT-1", product_name="Weather Shield")
    listing = client.get("/manufacturer/products").get_data(as_text=True)
    assert "Defined" in listing
    assert f'href="/manufacturer/formulations/new?product_id={bare["id"]}"' in listing

    detail = client.get(f"/manufacturer/products/{product['id']}").get_data(as_text=True)
    for text in ("Standard batch", "5 ingredients", "recipe for 100 L", "Edit recipe",
                 "Materials for a batch"):
        assert text in detail, text
    empty = client.get(f"/manufacturer/products/{bare['id']}").get_data(as_text=True)
    assert "No formulation has been defined for this product yet." in empty
    assert "Create formulation" in empty


def test_material_calculation_scales_the_recipe_and_links_to_production(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    html = client.get(f"/manufacturer/formulations/{formulation['id']}?quantity=200&unit=L"
                      ).get_data(as_text=True)
    # 200 L = 2 x the 100 L recipe: binder 40 L, TiO2 30 kg, CaCO3 40 000 g = 40 kg.
    for text in ("40 L", "30 kg", "40000 g", "= 40 kg"):
        assert text in html, text
    assert html.count("Sufficient") == 4  # CaCO3: 40 kg needed, 25 kg in stock
    assert "Short by 15 kg" in html
    assert "Production of this batch cannot start" in html
    assert "Plan this production batch" not in html
    assert f'/manufacturer/inventory/raw-materials/{materials["caco3"]["id"]}/purchase' in html

    # Within stock: the calculation offers a production batch, pre-filled.
    html = client.get(f"/manufacturer/formulations/{formulation['id']}?quantity=100&unit=L"
                      ).get_data(as_text=True)
    assert html.count("Sufficient") == 5
    link = re.search(r'href="(/manufacturer/production/new\?[^"]+)"', html).group(1)
    form = client.get(link.replace("&amp;", "&")).get_data(as_text=True)
    assert f'value="{formulation["id"]}" data-product="{product["id"]}" selected' in form
    assert re.search(r'name="planned_quantity"\s+value="100"', form)


def test_the_calculation_uses_free_stock_like_production_does(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation, quantity=100)
    start(client, batch["id"])  # commits 20 kg of the 25 kg of CaCO3
    html = client.get(f"/manufacturer/formulations/{formulation['id']}?quantity=100&unit=L"
                      ).get_data(as_text=True)
    calc = html.split("Materials needed for")[1]
    assert "Short by 15 kg" in calc and "20 kg committed to batches" in calc, calc[:3000]
    assert "Plan this production batch" not in html

    # Production agrees: a second batch cannot start, and no stock is deducted.
    second = new_batch(client, product, formulation, quantity=100)
    refused = start(client, second["id"], expected=409)
    assert "Not enough raw material stock" in refused["error"]["message"]
    assert stock(app, materials["caco3"]) == Decimal("25.000")

    # Buying the missing stock lets production go ahead.
    purchase(client, materials["caco3"], quantity="15")
    start(client, second["id"])


def test_an_inactive_formulation_cannot_be_used_for_production(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    client.post(f"/manufacturer/formulations/{formulation['id']}/status", data={"status": "INACTIVE"})
    html = client.get(f"/manufacturer/formulations/{formulation['id']}?quantity=10&unit=L"
                      ).get_data(as_text=True)
    assert "Plan this production batch" not in html
    response = client.post("/api/production/batches", json={
        "product_id": product["id"], "formulation_id": formulation["id"],
        "planned_quantity": 10, "unit": "L"})
    assert response.status_code == 400
    assert "formulation_id" in response.get_json()["error"]["fields"]


def test_raw_material_shows_only_the_current_formulations_using_it(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    edit_formulation(client, formulation, materials)
    detail = client.get(f"/manufacturer/raw-materials/{materials['binder']['id']}").get_data(
        as_text=True)
    used = detail.split("Used in formulations")[1].split("</section>")[0]
    assert "Improved batch" in used and "Standard batch" not in used

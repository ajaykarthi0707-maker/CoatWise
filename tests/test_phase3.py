"""Phase 3 tests - Product, Formulation and Raw Material Management, the REST
API, the manufacturer dashboard figures, access control and database rules.
Run with:  python -m pytest -v tests/test_phase3.py"""
from decimal import Decimal

import pymysql
import pytest

from database import db
from modules import formulations as formulation_module
from tests.conftest import ADMIN_EMAIL

MAKER = "maker@example.com"
RIVAL = "rival@example.com"


# --- Helpers --------------------------------------------------------------------------
def _sign_in(actions, role, email, client=None):
    """Register (through ``client``, which must be signed out), approve and sign in."""
    original = actions.client
    actions.client = client or original
    try:
        actions.approved_user(role, email)
    finally:
        actions.client = original
    assert actions.login(email, role, client=client).status_code == 302
    return actions.user(email)


@pytest.fixture()
def maker(actions):
    """An approved, signed-in manufacturer (on the default test client)."""
    return _sign_in(actions, "MANUFACTURER", MAKER)


@pytest.fixture()
def rival(app, actions):
    """A second manufacturer with its own client."""
    other = app.test_client()
    user = _sign_in(actions, "MANUFACTURER", RIVAL, client=other)
    return other, user


def product_payload(**overrides):
    data = {
        "product_name": "Premium Interior Emulsion",
        "product_code": "PIE-001",
        "category": "Interior Emulsion",
        "paint_type": "Water-based",
        "description": "Smooth matt finish.",
        "packaging_sizes": "1 L, 4 L, 10 L, 20 L",
        "unit": "L",
        "base_price": "245.50",
        "status": "ACTIVE",
    }
    data.update(overrides)
    return data


def material_payload(**overrides):
    data = {
        "material_name": "Titanium Dioxide",
        "material_code": "RM-TIO2",
        "category": "Pigment",
        "description": "Rutile grade",
        "unit": "kg",
        "opening_stock": "500",
        "minimum_stock": "50",
        "unit_price": "310.00",
        "supplier_name": "Kronos Chemicals",
        "supplier_contact": "+91 98765 00000",
        "storage_location": "Warehouse A",
        "status": "ACTIVE",
    }
    data.update(overrides)
    return data


def create_product(client, **overrides):
    response = client.post("/api/products", json=product_payload(**overrides))
    assert response.status_code == 201, response.get_json()
    return response.get_json()["data"]


def create_material(client, **overrides):
    response = client.post("/api/raw-materials", json=material_payload(**overrides))
    assert response.status_code == 201, response.get_json()
    return response.get_json()["data"]


def example_recipe(client):
    """The example from the specification: 100 L of Premium Interior Emulsion."""
    product = create_product(client)
    binder = create_material(client, material_name="Acrylic Binder", material_code="RM-BIND",
                             category="Binder", unit="L", opening_stock="800", minimum_stock="0")
    water = create_material(client, material_name="Water", material_code="RM-H2O",
                            category="Solvent", unit="L", opening_stock="5000", minimum_stock="0")
    tio2 = create_material(client)  # kg
    caco3 = create_material(client, material_name="Calcium Carbonate", material_code="RM-CACO3",
                            category="Extender", unit="kg", opening_stock="25", minimum_stock="0")
    additive = create_material(client, material_name="Additives", material_code="RM-ADD",
                               category="Additive", unit="L", opening_stock="40", minimum_stock="0")
    materials = {"binder": binder, "water": water, "tio2": tio2, "caco3": caco3, "additive": additive}
    items = [
        {"raw_material_id": binder["id"], "quantity": 20, "unit": "L"},
        {"raw_material_id": water["id"], "quantity": 35, "unit": "L"},
        {"raw_material_id": tio2["id"], "quantity": 15, "unit": "kg"},
        {"raw_material_id": caco3["id"], "quantity": 20000, "unit": "g"},
        {"raw_material_id": additive["id"], "quantity": 5, "unit": "L"},
    ]
    return product, materials, items


def formulation_payload(product_id, items, **overrides):
    data = {
        "product_id": product_id,
        "formulation_name": "Standard batch",
        "batch_quantity": 100,
        "batch_unit": "L",
        "status": "ACTIVE",
        "items": items,
    }
    data.update(overrides)
    return data


def create_formulation(client, product_id, items, **overrides):
    response = client.post("/api/formulations", json=formulation_payload(product_id, items, **overrides))
    assert response.status_code == 201, response.get_json()
    return response.get_json()["data"]


def count(app, table):
    with app.app_context():
        return db.query_one(f"SELECT COUNT(*) AS n FROM {table}")["n"]


# =========================================================================================
# Product Management
# =========================================================================================
def test_create_product_through_the_page(app, client, maker):
    response = client.post("/manufacturer/products/new", data=product_payload(product_code="pie-001"))
    assert response.status_code == 302
    location = response.headers["Location"]
    assert "/manufacturer/products/" in location

    with app.app_context():
        row = db.query_one("SELECT * FROM products WHERE manufacturer_id = %s", (maker["id"],))
    assert row["product_code"] == "PIE-001"  # codes are stored in capitals
    assert row["base_price"] == Decimal("245.50")
    assert row["packaging_sizes"] == "1 L, 4 L, 10 L, 20 L"
    assert row["status"] == "ACTIVE" and row["created_at"] and row["updated_at"]

    detail = client.get(location).get_data(as_text=True)
    for text in ("Premium Interior Emulsion", "PIE-001", "Interior Emulsion", "Water-based",
                 "₹245.50", "20 L", "Smooth matt finish."):
        assert text in detail, text


def test_view_products_list_and_api(client, maker):
    create_product(client)
    create_product(client, product_name="Weather Shield", product_code="EXT-1",
                   category="Exterior Emulsion")
    html = client.get("/manufacturer/products").get_data(as_text=True)
    assert "Premium Interior Emulsion" in html and "Weather Shield" in html

    body = client.get("/api/products").get_json()
    assert body["success"] is True
    assert {p["product_code"] for p in body["data"]} == {"PIE-001", "EXT-1"}
    one = body["data"][0]
    assert one["packaging_sizes"] and isinstance(one["packaging_sizes"], list)


def test_search_and_filter_products_by_category(client, maker):
    create_product(client)
    create_product(client, product_name="Weather Shield", product_code="EXT-1",
                   category="Exterior Emulsion", paint_type="Acrylic")
    create_product(client, product_name="Red Oxide Primer", product_code="PRM-1",
                   category="Primer", paint_type="Solvent-based", status="INACTIVE")

    def codes(**params):
        return {p["product_code"] for p in client.get("/api/products", query_string=params).get_json()["data"]}

    assert codes(category="Primer") == {"PRM-1"}
    assert codes(q="shield") == {"EXT-1"}
    assert codes(q="acrylic") == {"EXT-1"}  # paint type is searched too
    assert codes(status="INACTIVE") == {"PRM-1"}
    assert codes(q="100%") == set()  # wildcards are taken literally

    page = client.get("/manufacturer/products?category=Exterior+Emulsion").get_data(as_text=True)
    assert "Weather Shield" in page and "Red Oxide Primer" not in page


def test_update_product(app, client, maker):
    product = create_product(client)
    response = client.put(
        f"/api/products/{product['id']}",
        json=product_payload(product_name="Premium Interior Emulsion Plus", base_price="260",
                             packaging_sizes="4 L, 20 L", status="INACTIVE"),
    )
    assert response.status_code == 200
    data = response.get_json()["data"]
    assert data["product_name"] == "Premium Interior Emulsion Plus"
    assert data["base_price"] == 260.0 and data["status"] == "INACTIVE"
    assert data["packaging_sizes"] == ["4 L", "20 L"]

    # The page form works the same way.
    response = client.post(f"/manufacturer/products/{product['id']}/edit",
                           data=product_payload(product_name="Renamed"))
    assert response.status_code == 302
    with app.app_context():
        assert db.query_one("SELECT product_name FROM products WHERE id = %s",
                            (product["id"],))["product_name"] == "Renamed"


def test_delete_eligible_product(app, client, maker):
    first = create_product(client)
    second = create_product(client, product_code="PIE-002")

    response = client.delete(f"/api/products/{first['id']}")
    assert response.status_code == 200 and response.get_json()["data"]["deleted"] is True

    response = client.post(f"/manufacturer/products/{second['id']}/delete")
    assert response.status_code == 302
    assert count(app, "products") == 0


def test_product_with_formulation_cannot_be_deleted(app, client, maker):
    product, _, items = example_recipe(client)
    create_formulation(client, product["id"], items)

    response = client.delete(f"/api/products/{product['id']}")
    assert response.status_code == 409
    assert "formulation" in response.get_json()["error"]["message"]

    page = client.post(f"/manufacturer/products/{product['id']}/delete", follow_redirects=True)
    assert b"cannot be deleted" in page.data
    assert count(app, "products") == 1


def test_duplicate_product_code_is_rejected(client, maker, rival):
    create_product(client)
    response = client.post("/api/products", json=product_payload(product_code="pie-001"))
    assert response.status_code == 409
    assert "product_code" in response.get_json()["error"]["fields"]

    page = client.post("/manufacturer/products/new", data=product_payload())
    assert page.status_code == 400 and b"already have a product with the code" in page.data

    # Renaming another product to an existing code is refused too.
    other = create_product(client, product_code="PIE-002")
    assert client.put(f"/api/products/{other['id']}", json=product_payload()).status_code == 409

    # Codes are unique per manufacturer: another company may use the same code.
    rival_client, _ = rival
    assert rival_client.post("/api/products", json=product_payload()).status_code == 201


@pytest.mark.parametrize("field, value, message", [
    ("product_name", "", "Product name is required."),
    ("product_name", "x" * 151, "at most 150 characters"),
    ("product_code", "", "Product code is required."),
    ("product_code", "BAD CODE!", "may use only letters"),
    ("category", "", "Product category is required."),
    ("paint_type", "", "Paint type is required."),
    ("unit", "gallon", "must be one of"),
    ("base_price", "", "Base selling price is required."),
    ("base_price", "-1", "cannot be negative"),
    ("base_price", "abc", "must be a number"),
    ("base_price", "10.999", "at most 2 decimal places"),
    ("packaging_sizes", "", "at least one packaging size"),
    ("packaging_sizes", "4 L, large", "is not a valid size"),
    ("packaging_sizes", "1 kg", "does not match the product's unit"),
    ("packaging_sizes", "0 L", "greater than zero"),
    ("status", "DELETED", "Active or Inactive"),
])
def test_invalid_product_input_is_rejected(app, client, maker, field, value, message):
    response = client.post("/api/products", json=product_payload(**{field: value}))
    assert response.status_code == 400
    body = response.get_json()
    assert body["success"] is False
    assert message in body["error"]["fields"][field]

    page = client.post("/manufacturer/products/new", data=product_payload(**{field: value}))
    assert page.status_code == 400
    assert count(app, "products") == 0


def test_api_rejects_non_json_body(client, maker):
    response = client.post("/api/products", data="not json", content_type="text/plain")
    assert response.status_code == 400
    assert response.get_json()["error"]["message"] == "Request body must be a JSON object."


# =========================================================================================
# Raw Material Management
# =========================================================================================
def test_create_raw_material(app, client, maker):
    material = create_material(client)
    assert material["opening_stock"] == 500.0
    assert material["current_stock"] == 500.0  # starts at the opening stock
    assert material["minimum_stock"] == 50.0 and material["low_stock"] is False

    response = client.post("/manufacturer/raw-materials/new",
                           data=material_payload(material_code="RM-CACO3", current_stock="120.5"))
    assert response.status_code == 302
    with app.app_context():
        row = db.query_one("SELECT * FROM raw_materials WHERE material_code = 'RM-CACO3'")
    assert row["current_stock"] == Decimal("120.500")
    assert row["supplier_name"] == "Kronos Chemicals" and row["storage_location"] == "Warehouse A"

    html = client.get(response.headers["Location"]).get_data(as_text=True)
    for text in ("Titanium Dioxide", "RM-CACO3", "Kronos Chemicals", "120.5", "₹310.00"):
        assert text in html, text


def test_update_raw_material(app, client, maker):
    material = create_material(client)
    response = client.put(
        f"/api/raw-materials/{material['id']}",
        json=material_payload(current_stock="420.25", unit_price="299.99",
                              supplier_name="New Supplier Ltd", storage_location="Rack 9"),
    )
    assert response.status_code == 200
    data = response.get_json()["data"]
    assert data["current_stock"] == 420.25 and data["unit_price"] == 299.99
    assert data["supplier_name"] == "New Supplier Ltd" and data["opening_stock"] == 500.0

    # When editing, the available stock must be stated explicitly.
    response = client.put(f"/api/raw-materials/{material['id']}", json=material_payload())
    assert response.status_code == 400
    assert "current_stock" in response.get_json()["error"]["fields"]

    # Page form + activate / deactivate. The web form saves the details but never
    # the stock figure: stock changes through purchases, adjustments and production.
    client.post(f"/manufacturer/raw-materials/{material['id']}/edit",
                data=material_payload(current_stock="10", unit_price="250", status="ACTIVE"))
    client.post(f"/manufacturer/raw-materials/{material['id']}/status", data={"status": "INACTIVE"})
    with app.app_context():
        row = db.query_one("SELECT current_stock, unit_price, status FROM raw_materials "
                           "WHERE id = %s", (material["id"],))
    assert row["current_stock"] == Decimal("420.250") and row["status"] == "INACTIVE"
    assert row["unit_price"] == Decimal("250.00")


@pytest.mark.parametrize("value, message", [
    ("", "Opening stock is required."),
    ("lots", "must be a number"),
    ("1.2345", "at most 3 decimal places"),
    ("NaN", "must be a number"),
    ("1e20", "too large"),
])
def test_opening_stock_is_validated(client, maker, value, message):
    response = client.post("/api/raw-materials", json=material_payload(opening_stock=value))
    assert response.status_code == 400
    assert message in response.get_json()["error"]["fields"]["opening_stock"]


@pytest.mark.parametrize("field", ["opening_stock", "current_stock", "minimum_stock", "unit_price"])
def test_negative_stock_and_price_are_rejected(app, client, maker, field):
    response = client.post("/api/raw-materials", json=material_payload(**{field: "-5"}))
    assert response.status_code == 400
    assert "cannot be negative" in response.get_json()["error"]["fields"][field]
    page = client.post("/manufacturer/raw-materials/new", data=material_payload(**{field: "-5"}))
    assert page.status_code == 400
    assert count(app, "raw_materials") == 0


def test_database_refuses_negative_stock(app, client, maker):
    material = create_material(client)
    with app.app_context(), pytest.raises(pymysql.err.OperationalError):
        db.execute("UPDATE raw_materials SET current_stock = -1 WHERE id = %s", (material["id"],))


def test_duplicate_material_code_is_rejected(client, maker, rival):
    create_material(client)
    response = client.post("/api/raw-materials", json=material_payload(material_code="rm-tio2"))
    assert response.status_code == 409
    assert "material_code" in response.get_json()["error"]["fields"]
    page = client.post("/manufacturer/raw-materials/new", data=material_payload())
    assert page.status_code == 400 and b"already have a raw material with the code" in page.data

    rival_client, _ = rival
    assert rival_client.post("/api/raw-materials", json=material_payload()).status_code == 201


@pytest.mark.parametrize("current, minimum, status, low", [
    ("49.999", "50", "ACTIVE", True),   # below the threshold
    ("50", "50", "ACTIVE", True),       # at the threshold
    ("50.001", "50", "ACTIVE", False),  # above it
    ("0", "0", "ACTIVE", False),        # 0 = no threshold set
    ("5", "50", "INACTIVE", False),     # inactive materials are not flagged
])
def test_minimum_stock_threshold(client, maker, current, minimum, status, low):
    material = create_material(client, current_stock=current, minimum_stock=minimum, status=status)
    assert material["low_stock"] is low

    stats = client.get("/api/dashboard/stats").get_json()["data"]
    assert stats["low_stock_materials"] == (1 if low else 0)
    flagged = client.get("/api/dashboard/low-stock").get_json()["data"]
    assert [m["id"] for m in flagged] == ([material["id"]] if low else [])
    listed = client.get("/api/raw-materials?stock=low").get_json()["data"]
    assert len(listed) == (1 if low else 0)


def test_search_and_filter_raw_materials(client, maker):
    create_material(client)
    create_material(client, material_name="Acrylic Binder", material_code="RM-BIND",
                    category="Binder", unit="L", supplier_name="Binders India")
    html = client.get("/manufacturer/raw-materials?category=Binder").get_data(as_text=True)
    assert "Acrylic Binder" in html and "Titanium Dioxide" not in html
    found = client.get("/api/raw-materials?q=binders").get_json()["data"]  # by supplier
    assert [m["material_code"] for m in found] == ["RM-BIND"]


def test_delete_raw_material_only_when_unused(app, client, maker):
    spare = create_material(client, material_code="RM-SPARE")
    assert client.delete(f"/api/raw-materials/{spare['id']}").status_code == 200

    product, materials, items = example_recipe(client)
    create_formulation(client, product["id"], items)
    used = materials["tio2"]
    response = client.delete(f"/api/raw-materials/{used['id']}")
    assert response.status_code == 409
    page = client.post(f"/manufacturer/raw-materials/{used['id']}/delete", follow_redirects=True)
    assert b"cannot be deleted" in page.data
    assert count(app, "raw_materials") == 5


def test_creating_a_formulation_does_not_change_stock(app, client, maker):
    product, materials, items = example_recipe(client)
    before = {m["id"]: m["current_stock"] for m in client.get("/api/raw-materials").get_json()["data"]}
    formulation = create_formulation(client, product["id"], items)
    client.get(f"/api/formulations/{formulation['id']}/requirements?quantity=1000&unit=L")
    after = {m["id"]: m["current_stock"] for m in client.get("/api/raw-materials").get_json()["data"]}
    assert before == after


# =========================================================================================
# Formulation Management
# =========================================================================================
def test_create_formulation_with_multiple_ingredients(app, client, maker):
    product, materials, items = example_recipe(client)
    formulation = create_formulation(client, product["id"], items)

    assert formulation["version_number"] == 1 and formulation["status"] == "ACTIVE"
    assert formulation["product_id"] == product["id"]
    assert len(formulation["items"]) == 5
    assert [i["line_no"] for i in formulation["items"]] == [1, 2, 3, 4, 5]
    # Mass and volume are totalled separately: 15 kg + 20 000 g = 35 kg; 20 + 35 + 5 = 60 L.
    assert formulation["total_requirement"] == [
        {"unit": "kg", "quantity": 35.0}, {"unit": "L", "quantity": 60.0},
    ]
    assert count(app, "formulation_items") == 5

    detail = client.get(f"/manufacturer/formulations/{formulation['id']}").get_data(as_text=True)
    for text in ("Standard batch", "Acrylic Binder", "20000 g", "35 kg", "60 L"):
        assert text in detail, text
    # Versions are kept internally but not shown on the screens.
    assert "Version history" not in detail and "Version 1" not in detail


def test_create_formulation_through_the_page(app, client, maker):
    product, materials, _ = example_recipe(client)
    response = client.post("/manufacturer/formulations/new", data={
        "product_id": product["id"],
        "formulation_name": "Form batch",
        "batch_quantity": "100",
        "batch_unit": "L",
        "status": "ACTIVE",
        "item_material": [materials["binder"]["id"], materials["tio2"]["id"], ""],
        "item_quantity": ["20", "15", ""],
        "item_unit": ["L", "kg", "kg"],
    })
    assert response.status_code == 302, response.get_data(as_text=True)
    assert count(app, "formulations") == 1 and count(app, "formulation_items") == 2


@pytest.mark.parametrize("requested, unit, expected", [
    ("200", "L", {"binder": 40, "tio2": 30, "caco3": 40000}),
    ("200000", "ml", {"binder": 40, "tio2": 30, "caco3": 40000}),
    ("50", "L", {"binder": 10, "tio2": 7.5, "caco3": 10000}),
    ("100", "L", {"binder": 20, "tio2": 15, "caco3": 20000}),
])
def test_scaled_ingredient_requirements(client, maker, requested, unit, expected):
    product, materials, items = example_recipe(client)
    formulation = create_formulation(client, product["id"], items)

    response = client.get(f"/api/formulations/{formulation['id']}/requirements",
                          query_string={"quantity": requested, "unit": unit})
    assert response.status_code == 200
    data = response.get_json()["data"]
    by_material = {line["raw_material_id"]: line for line in data["lines"]}
    for key, qty in expected.items():
        assert by_material[materials[key]["id"]]["required_quantity"] == qty, key


def test_scaling_converts_to_stock_units_and_checks_availability(client, maker):
    product, materials, items = example_recipe(client)
    formulation = create_formulation(client, product["id"], items)
    data = client.get(f"/api/formulations/{formulation['id']}/requirements?quantity=200&unit=L").get_json()["data"]
    caco3 = next(l for l in data["lines"] if l["raw_material_id"] == materials["caco3"]["id"])
    # 40 000 g = 40 kg needed, only 25 kg in stock.
    assert caco3["required_in_stock_unit"] == 40.0 and caco3["stock_unit"] == "kg"
    assert caco3["sufficient"] is False
    binder = next(l for l in data["lines"] if l["raw_material_id"] == materials["binder"]["id"])
    assert binder["sufficient"] is True
    assert data["totals"] == [{"unit": "kg", "quantity": 70.0}, {"unit": "L", "quantity": 120.0}]

    page = client.get(f"/manufacturer/formulations/{formulation['id']}?quantity=200&unit=L")
    html = page.get_data(as_text=True)
    assert page.status_code == 200 and "40000 g" in html and "Short" in html


def test_incompatible_units_are_rejected(app, client, maker):
    product, materials, items = example_recipe(client)

    # Ingredient: titanium dioxide is stocked in kg, so litres are refused.
    bad_items = [dict(items[0]), {"raw_material_id": materials["tio2"]["id"], "quantity": 15, "unit": "L"}]
    response = client.post("/api/formulations", json=formulation_payload(product["id"], bad_items))
    assert response.status_code == 400
    assert "not a compatible unit" in response.get_json()["error"]["fields"]["items.1"]

    # Batch: the product is sold in litres, so a batch in kg is refused.
    response = client.post("/api/formulations", json=formulation_payload(product["id"], items, batch_unit="kg"))
    assert response.status_code == 400
    assert "batch_unit" in response.get_json()["error"]["fields"]
    assert count(app, "formulations") == 0

    # Calculation: a litre-based batch cannot be scaled to kilograms.
    formulation = create_formulation(client, product["id"], items)
    response = client.get(f"/api/formulations/{formulation['id']}/requirements?quantity=10&unit=kg")
    assert response.status_code == 400
    assert "not a compatible unit" in response.get_json()["error"]["fields"]["unit"]
    page = client.get(f"/manufacturer/formulations/{formulation['id']}?quantity=10&unit=kg")
    assert page.status_code == 400


@pytest.mark.parametrize("change, field, message", [
    ({"items": []}, "items", "at least one ingredient"),
    ({"items": "binder"}, "items", "must be a list"),
    ({"batch_quantity": 0}, "batch_quantity", "greater than zero"),
    ({"batch_quantity": -100}, "batch_quantity", "cannot be negative"),
    ({"formulation_name": ""}, "formulation_name", "is required"),
])
def test_invalid_formulation_input(client, maker, change, field, message):
    product, _, items = example_recipe(client)
    payload = formulation_payload(product["id"], items)
    payload.update(change)
    response = client.post("/api/formulations", json=payload)
    assert response.status_code == 400
    assert message in response.get_json()["error"]["fields"][field]


def test_ingredient_rules(client, maker):
    product, materials, items = example_recipe(client)
    tio2 = materials["tio2"]["id"]

    duplicate = items + [{"raw_material_id": tio2, "quantity": 1, "unit": "kg"}]
    body = client.post("/api/formulations", json=formulation_payload(product["id"], duplicate)).get_json()
    assert "listed more than once" in body["error"]["fields"]["items.5"]

    zero = [{"raw_material_id": tio2, "quantity": 0, "unit": "kg"}]
    body = client.post("/api/formulations", json=formulation_payload(product["id"], zero)).get_json()
    assert "greater than zero" in body["error"]["fields"]["items.0"]

    client.put(f"/api/raw-materials/{tio2}", json=material_payload(current_stock="1", status="INACTIVE"))
    body = client.post("/api/formulations", json=formulation_payload(product["id"], items)).get_json()
    assert "inactive" in body["error"]["fields"]["items.2"]


def test_nonexistent_product_or_material_references_are_rejected(app, client, maker, rival):
    product, materials, items = example_recipe(client)

    response = client.post("/api/formulations", json=formulation_payload(999999, items))
    assert response.status_code == 400
    assert response.get_json()["error"]["fields"]["product_id"] == "Choose one of your products."

    missing = [{"raw_material_id": 999999, "quantity": 5, "unit": "kg"}]
    response = client.post("/api/formulations", json=formulation_payload(product["id"], missing))
    assert response.status_code == 400
    assert response.get_json()["error"]["fields"]["items.0"] == "Choose one of your raw materials."

    # Another manufacturer's product and material count as nonexistent.
    rival_client, _ = rival
    rival_product = create_product(rival_client, product_code="R-1")
    rival_material = create_material(rival_client, material_code="R-M")
    response = client.post("/api/formulations", json=formulation_payload(rival_product["id"], items))
    assert response.status_code == 400
    theirs = [{"raw_material_id": rival_material["id"], "quantity": 5, "unit": "kg"}]
    response = client.post("/api/formulations", json=formulation_payload(product["id"], theirs))
    assert response.status_code == 400
    assert count(app, "formulations") == 0


def test_update_formulation_creates_a_new_version(app, client, maker):
    product, materials, items = example_recipe(client)
    v1 = create_formulation(client, product["id"], items)

    changed = [dict(i) for i in items]
    changed[0]["quantity"] = 22  # more binder
    response = client.put(f"/api/formulations/{v1['id']}",
                          json=formulation_payload(product["id"], changed, formulation_name="Improved batch"))
    assert response.status_code == 201
    v2 = response.get_json()["data"]
    assert v2["version_number"] == 2 and v2["previous_version_id"] == v1["id"]
    assert v2["formulation_name"] == "Improved batch"
    assert v2["items"][0]["quantity"] == 22.0

    # Version 1 is preserved unchanged, and only the new version is active.
    old = client.get(f"/api/formulations/{v1['id']}").get_json()["data"]
    assert old["formulation_name"] == "Standard batch" and old["items"][0]["quantity"] == 20.0
    assert old["status"] == "INACTIVE" and v2["status"] == "ACTIVE"

    versions = client.get(f"/api/formulations/{v1['id']}/versions").get_json()["data"]
    assert [v["version_number"] for v in versions] == [2, 1]

    # The product cannot be swapped by an update.
    other = create_product(client, product_code="OTHER")
    response = client.put(f"/api/formulations/{v2['id']}",
                          json=formulation_payload(other["id"], items))
    assert client.get(f"/api/formulations/{response.get_json()['data']['id']}").get_json()["data"]["product_id"] == product["id"]


def test_formulation_versioning_and_activation(app, client, maker):
    product, materials, items = example_recipe(client)
    v1 = create_formulation(client, product["id"], items)
    v2 = create_formulation(client, product["id"], items, formulation_name="Trial", status="INACTIVE")
    assert v2["version_number"] == 2
    assert client.get(f"/api/formulations/{v1['id']}").get_json()["data"]["status"] == "ACTIVE"

    # Activating version 2 deactivates version 1.
    response = client.patch(f"/api/formulations/{v2['id']}/status", json={"status": "ACTIVE"})
    assert response.status_code == 200
    statuses = {v["version_number"]: v["status"] for v in
                client.get(f"/api/formulations/{v1['id']}/versions").get_json()["data"]}
    assert statuses == {1: "INACTIVE", 2: "ACTIVE"}

    # Through the page as well, then deactivate everything.
    client.post(f"/manufacturer/formulations/{v1['id']}/status", data={"status": "ACTIVE"})
    client.post(f"/manufacturer/formulations/{v1['id']}/status", data={"status": "INACTIVE"})
    with app.app_context():
        assert db.query_one("SELECT COUNT(*) AS n FROM formulations WHERE status = 'ACTIVE'")["n"] == 0

    assert client.patch(f"/api/formulations/{v1['id']}/status", json={"status": "X"}).status_code == 400

    # Page edit saves a third version.
    response = client.post(f"/manufacturer/formulations/{v1['id']}/edit", data={
        "formulation_name": "Third", "batch_quantity": "50", "batch_unit": "L", "status": "ACTIVE",
        "item_material": [materials["water"]["id"]], "item_quantity": ["30"], "item_unit": ["L"],
    })
    assert response.status_code == 302
    with app.app_context():
        row = db.query_one("SELECT version_number, batch_quantity FROM formulations "
                           "ORDER BY version_number DESC LIMIT 1")
    assert row["version_number"] == 3 and row["batch_quantity"] == Decimal("50.000")


# =========================================================================================
# Dashboard
# =========================================================================================
def test_manufacturer_dashboard_shows_database_figures(client, maker):
    product, materials, items = example_recipe(client)
    create_product(client, product_code="OLD", status="INACTIVE")
    create_formulation(client, product["id"], items)
    create_formulation(client, product["id"], items)  # version 2
    create_material(client, material_code="LOW-1", current_stock="5", minimum_stock="10")

    stats = client.get("/api/dashboard/stats").get_json()["data"]
    assert stats["products"] == {"total": 2, "active": 1, "inactive": 1}
    assert stats["formulations"]["total"] == 2 and stats["formulations"]["active"] == 1
    assert stats["raw_materials"]["total"] == 6
    assert stats["low_stock_materials"] == 1

    html = client.get("/dashboard/manufacturer").get_data(as_text=True)

    def tile(label):
        return html.split(label)[1].split('<span class="cw-tile-value">')[1].split("<")[0]

    # The simplified dashboard keeps one figure from these modules, with an alert.
    assert tile("Low-stock materials") == "1"
    assert "Low stock:" in html
    for path in ("/manufacturer/formulations", "/manufacturer/raw-materials"):
        assert f'href="{path}"' in html
    # Products sit under Formulations and are linked from its pages.
    assert 'href="/manufacturer/products"' in client.get("/manufacturer/formulations").get_data(
        as_text=True)


def test_manufacturer_pages_render_with_empty_states(client, maker):
    for path, text in (
        ("/manufacturer/products", "You have not added any products yet."),
        ("/manufacturer/raw-materials", "You have not added any raw materials yet."),
        ("/manufacturer/formulations", "No formulations have been created yet."),
        ("/manufacturer/formulations/new", "Add a product first"),
        ("/manufacturer/products/new", "Add product"),
        ("/manufacturer/raw-materials/new", "Add raw material"),
    ):
        page = client.get(path)
        assert page.status_code == 200, path
        assert text in page.get_data(as_text=True), path


# =========================================================================================
# Security
# =========================================================================================
API_READS = ["/api/products", "/api/raw-materials", "/api/formulations",
             "/api/dashboard/stats", "/api/dashboard/low-stock"]
PAGES = ["/manufacturer/products", "/manufacturer/products/new", "/manufacturer/raw-materials",
         "/manufacturer/raw-materials/new", "/manufacturer/formulations",
         "/manufacturer/formulations/new"]


@pytest.mark.parametrize("path", API_READS + ["/api/products/1", "/api/formulations/1/requirements"])
def test_unauthenticated_api_requests_get_401(client, path):
    response = client.get(path)
    assert response.status_code == 401
    assert response.get_json() == {"success": False, "error": {"message": "Authentication required."}}


@pytest.mark.parametrize("path", PAGES + ["/manufacturer/products/1", "/admin/manufacturing"])
def test_unauthenticated_pages_redirect_to_login(client, path):
    response = client.get(path)
    assert response.status_code == 302 and "/login" in response.headers["Location"]


def test_unauthenticated_writes_are_refused(app, client):
    assert client.post("/api/products", json=product_payload()).status_code == 401
    response = client.post("/manufacturer/products/new", data=product_payload())
    assert response.status_code == 302 and "/login" in response.headers["Location"]
    assert count(app, "products") == 0


def test_dealer_cannot_use_manufacturer_management(app, client, actions):
    _sign_in(actions, "DEALER", "dealer@example.com")
    for path in API_READS:
        assert client.get(path).status_code == 403, path
    assert client.post("/api/products", json=product_payload()).status_code == 403
    assert client.post("/api/raw-materials", json=material_payload()).status_code == 403
    for path in PAGES:
        assert client.get(path).status_code == 403, path
    assert client.post("/manufacturer/products/new", data=product_payload()).status_code == 403
    assert count(app, "products") == 0 and count(app, "raw_materials") == 0


def test_distributor_cannot_modify_manufacturer_products(app, client, actions, maker):
    product = create_product(client)
    material = create_material(client)
    actions.logout()
    _sign_in(actions, "DISTRIBUTOR", "distributor@example.com")

    assert client.put(f"/api/products/{product['id']}", json=product_payload(product_name="Hacked")).status_code == 403
    assert client.delete(f"/api/products/{product['id']}").status_code == 403
    assert client.put(f"/api/raw-materials/{material['id']}", json=material_payload()).status_code == 403
    assert client.post(f"/manufacturer/products/{product['id']}/edit",
                       data=product_payload(product_name="Hacked")).status_code == 403
    assert client.post(f"/manufacturer/products/{product['id']}/delete").status_code == 403
    assert client.post(f"/manufacturer/products/{product['id']}/status",
                       data={"status": "INACTIVE"}).status_code == 403
    assert client.get(f"/api/products/{product['id']}").status_code == 403

    with app.app_context():
        row = db.query_one("SELECT product_name, status FROM products WHERE id = %s", (product["id"],))
    assert row == {"product_name": "Premium Interior Emulsion", "status": "ACTIVE"}


def test_manufacturer_cannot_access_another_manufacturers_records(app, client, maker, rival):
    product, materials, items = example_recipe(client)
    formulation = create_formulation(client, product["id"], items)
    material_id = materials["tio2"]["id"]
    rival_client, _ = rival

    # Not listed ...
    for path in ("/api/products", "/api/raw-materials", "/api/formulations"):
        assert rival_client.get(path).get_json()["data"] == [], path
    assert rival_client.get("/api/dashboard/stats").get_json()["data"]["products"]["total"] == 0

    # ... not readable ...
    for path in (f"/api/products/{product['id']}", f"/api/raw-materials/{material_id}",
                 f"/api/formulations/{formulation['id']}",
                 f"/api/formulations/{formulation['id']}/versions",
                 f"/api/formulations/{formulation['id']}/requirements?quantity=1"):
        assert rival_client.get(path).status_code == 404, path
    for path in (f"/manufacturer/products/{product['id']}", f"/manufacturer/products/{product['id']}/edit",
                 f"/manufacturer/raw-materials/{material_id}", f"/manufacturer/formulations/{formulation['id']}",
                 f"/manufacturer/formulations/{formulation['id']}/edit"):
        assert rival_client.get(path).status_code == 404, path

    # ... and not changeable.
    assert rival_client.put(f"/api/products/{product['id']}", json=product_payload(product_name="X")).status_code == 404
    assert rival_client.delete(f"/api/products/{product['id']}").status_code == 404
    assert rival_client.put(f"/api/raw-materials/{material_id}", json=material_payload()).status_code == 404
    assert rival_client.delete(f"/api/raw-materials/{material_id}").status_code == 404
    assert rival_client.put(f"/api/formulations/{formulation['id']}",
                            json=formulation_payload(product["id"], items)).status_code == 404
    assert rival_client.patch(f"/api/formulations/{formulation['id']}/status",
                              json={"status": "INACTIVE"}).status_code == 404
    assert rival_client.post(f"/manufacturer/products/{product['id']}/delete").status_code == 404
    assert rival_client.post(f"/manufacturer/raw-materials/{material_id}/status",
                             data={"status": "INACTIVE"}).status_code == 404
    assert rival_client.post(f"/manufacturer/formulations/{formulation['id']}/status",
                             data={"status": "INACTIVE"}).status_code == 404

    assert count(app, "products") == 1 and count(app, "formulations") == 1
    with app.app_context():
        assert db.query_one("SELECT status FROM formulations")["status"] == "ACTIVE"


def test_admin_has_read_only_access(app, client, actions, maker):
    product, materials, items = example_recipe(client)
    formulation = create_formulation(client, product["id"], items)
    actions.logout()
    actions.create_admin()
    assert actions.login(ADMIN_EMAIL, "ADMIN").status_code == 302

    # Read: overview pages and API (with the manufacturer named for lists).
    overview = client.get("/admin/manufacturing").get_data(as_text=True)
    assert "ABC Paint Industries" in overview
    detail = client.get(f"/admin/manufacturing/{maker['id']}").get_data(as_text=True)
    assert "Premium Interior Emulsion" in detail and "Titanium Dioxide" in detail
    assert client.get("/admin/manufacturing/999999").status_code == 404

    assert client.get("/api/products").status_code == 400  # manufacturer_id required
    listed = client.get(f"/api/products?manufacturer_id={maker['id']}").get_json()["data"]
    assert [p["id"] for p in listed] == [product["id"]]
    assert client.get(f"/api/formulations/{formulation['id']}").status_code == 200
    assert client.get(f"/api/dashboard/stats?manufacturer_id={maker['id']}").status_code == 200

    # No changes, and the manufacturer pages stay closed.
    assert client.post("/api/products", json=product_payload(product_code="ADM")).status_code == 403
    assert client.put(f"/api/products/{product['id']}", json=product_payload()).status_code == 403
    assert client.delete(f"/api/products/{product['id']}").status_code == 403
    assert client.patch(f"/api/formulations/{formulation['id']}/status", json={"status": "INACTIVE"}).status_code == 403
    assert client.get("/manufacturer/products").status_code == 403
    assert count(app, "products") == 1


def test_other_roles_cannot_open_admin_overview(client, maker):
    assert client.get("/admin/manufacturing").status_code == 403


def test_api_requires_csrf_token_when_enabled(app, client, maker):
    app.config["WTF_CSRF_ENABLED"] = True
    response = client.post("/api/products", json=product_payload())
    assert response.status_code == 400
    assert response.get_json()["success"] is False
    token = client.get("/api/csrf-token").get_json()["data"]["csrf_token"]
    response = client.post("/api/products", json=product_payload(), headers={"X-CSRFToken": token})
    assert response.status_code == 201


def test_api_never_exposes_account_secrets(client, maker):
    product, _, items = example_recipe(client)
    create_formulation(client, product["id"], items)
    for path in API_READS:
        text = client.get(path).get_data(as_text=True)
        assert "password" not in text.lower(), path


# =========================================================================================
# Database
# =========================================================================================
def test_foreign_keys_tie_records_to_one_manufacturer(app, client, maker, rival):
    product, materials, items = example_recipe(client)
    formulation = create_formulation(client, product["id"], items)
    _, rival_user = rival

    with app.app_context():
        # A formulation must reference a product of the same manufacturer.
        with pytest.raises(pymysql.err.IntegrityError):
            db.execute(
                "INSERT INTO formulations (manufacturer_id, product_id, formulation_name, "
                "version_number, batch_quantity, batch_unit) VALUES (%s, %s, 'x', 9, 1, 'L')",
                (rival_user["id"], product["id"]),
            )
        # An ingredient must reference an existing material of the same manufacturer.
        for material_id, owner in ((999999, maker["id"]), (materials["tio2"]["id"], rival_user["id"])):
            with pytest.raises(pymysql.err.IntegrityError):
                db.execute(
                    "INSERT INTO formulation_items (formulation_id, manufacturer_id, "
                    "raw_material_id, quantity, unit, line_no) VALUES (%s, %s, %s, 1, 'kg', 9)",
                    (formulation["id"], owner, material_id),
                )
        # Products and materials in use cannot be deleted underneath a formulation.
        with pytest.raises(pymysql.err.IntegrityError):
            db.execute("DELETE FROM products WHERE id = %s", (product["id"],))
        with pytest.raises(pymysql.err.IntegrityError):
            db.execute("DELETE FROM raw_materials WHERE id = %s", (materials["tio2"]["id"],))
        # Deleting a formulation removes its ingredient rows with it.
        db.execute("DELETE FROM formulations WHERE id = %s", (formulation["id"],))
        assert db.query_one("SELECT COUNT(*) AS n FROM formulation_items")["n"] == 0


def test_data_is_persisted_exactly(app, client, maker):
    product, materials, items = example_recipe(client)
    formulation = create_formulation(client, product["id"], items, batch_quantity="100.125")
    with app.app_context():
        row = db.query_one("SELECT * FROM formulations WHERE id = %s", (formulation["id"],))
        stored = db.query_all("SELECT raw_material_id, quantity, unit FROM formulation_items "
                              "WHERE formulation_id = %s ORDER BY line_no", (formulation["id"],))
    assert row["batch_quantity"] == Decimal("100.125") and row["manufacturer_id"] == maker["id"]
    assert [(r["raw_material_id"], r["quantity"], r["unit"]) for r in stored] == [
        (i["raw_material_id"], Decimal(str(i["quantity"])).quantize(Decimal("0.001")), i["unit"])
        for i in items
    ]


def test_formulation_save_rolls_back_on_failure(app, client, maker):
    product, materials, items = example_recipe(client)
    create_formulation(client, product["id"], items)  # version 1 stays ACTIVE

    data = {
        "product_id": product["id"], "formulation_name": "Broken", "batch_quantity": Decimal("100"),
        "batch_unit": "L", "status": "ACTIVE",
        "items": [
            {"raw_material_id": materials["binder"]["id"], "quantity": Decimal("20"), "unit": "L"},
            {"raw_material_id": 999999, "quantity": Decimal("1"), "unit": "kg"},  # fails
        ],
    }
    with app.test_request_context():
        with pytest.raises(pymysql.err.IntegrityError):
            formulation_module.create_formulation(maker["id"], data)

    # Nothing from the failed save remains, and version 1 was not deactivated.
    with app.app_context():
        rows = db.query_all("SELECT version_number, status FROM formulations")
        assert rows == [{"version_number": 1, "status": "ACTIVE"}]
        assert db.query_one("SELECT COUNT(*) AS n FROM formulation_items")["n"] == 5

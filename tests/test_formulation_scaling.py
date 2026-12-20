"""Formulation -> production scaling: the per-1 L recipe, the batch requirement,
the stock check and the stock deduction must all use the same figures.

Required material = recipe quantity x (production quantity / recipe batch quantity).
"""
from decimal import Decimal

import pytest

from modules import formulations
from tests.test_phase3 import (  # noqa: F401  (maker and rival are fixtures)
    _sign_in, create_formulation, create_material, create_product, example_recipe, maker, rival,
)
from tests.test_phase4 import new_batch, q1, start

QUANTITIES = [1, 10, 50, 100, 180]


def per_litre_recipe(client):
    """A recipe written for 1 L, in mixed units (g, ml, kg, L)."""
    product = create_product(client)
    tio2 = create_material(client)  # kg, 500 in stock
    water = create_material(client, material_name="Water", material_code="RM-H2O",
                            category="Solvent", unit="L", opening_stock="10000", minimum_stock="0")
    binder = create_material(client, material_name="Acrylic Binder", material_code="RM-BIND",
                             category="Binder", unit="L", opening_stock="10000", minimum_stock="0")
    filler = create_material(client, material_name="Calcium Carbonate", material_code="RM-CACO3",
                             category="Extender", unit="kg", opening_stock="10000", minimum_stock="0")
    items = [
        {"raw_material_id": tio2["id"], "quantity": 100, "unit": "g"},       # 100 g per 1 L
        {"raw_material_id": water["id"], "quantity": 250, "unit": "ml"},     # 250 ml per 1 L
        {"raw_material_id": binder["id"], "quantity": "0.3", "unit": "L"},   # 0.3 L per 1 L
        {"raw_material_id": filler["id"], "quantity": "0.15", "unit": "kg"},  # 0.15 kg per 1 L
    ]
    formulation = create_formulation(client, product["id"], items, batch_quantity=1)
    # Per production litre, in each material's stock unit.
    per_litre = {tio2["id"]: Decimal("0.1"), water["id"]: Decimal("0.25"),
                 binder["id"]: Decimal("0.3"), filler["id"]: Decimal("0.15")}
    return product, formulation, per_litre


def stock(app, ids):
    return {i: q1(app, "SELECT current_stock FROM raw_materials WHERE id = %s", (i,))["current_stock"]
            for i in ids}


# --- Unit maths --------------------------------------------------------------------------
def test_per_base_unit():
    assert formulations.per_base_unit(100, "g", 1, "L") == (Decimal("100.000"), "g", "L")
    assert formulations.per_base_unit(15, "kg", 100, "L") == (Decimal("150.000"), "g", "L")
    assert formulations.per_base_unit(20, "L", 100, "L") == (Decimal("200.000"), "ml", "L")
    assert formulations.per_base_unit(20000, "g", 100, "L") == (Decimal("200.000"), "g", "L")
    assert formulations.per_base_unit(5, "kg", 2, "L") == (Decimal("2.500"), "kg", "L")
    # A recipe written for 500 ml: 50 g per 500 ml = 100 g per 1 L.
    assert formulations.per_base_unit(50, "g", 500, "ml") == (Decimal("100.000"), "g", "L")
    assert formulations.per_base_unit(3, "pcs", 10, "kg") == (Decimal("0.300"), "pcs", "kg")


def test_spec_example_tio2_100_g_per_litre_is_10_kg_for_100_litres(app, client, maker):
    _, formulation, _ = per_litre_recipe(client)
    f = q1(app, "SELECT * FROM formulations WHERE id = %s", (formulation["id"],))
    with app.app_context():
        items = formulations.get_items(formulation["id"])
        result = formulations.scale(f, items, Decimal("100"), "L")
    tio2 = result["lines"][0]
    assert tio2["required_quantity"] == Decimal("10000.000") and tio2["unit"] == "g"
    assert tio2["required_in_stock_unit"] == Decimal("10.000") and tio2["stock_unit"] == "kg"
    assert (tio2["per_unit_quantity"], tio2["per_unit_unit"]) == (Decimal("100.000"), "g")
    assert result["scale_factor"] == Decimal("100")
    # 100 L asked in ml gives the same result.
    with app.app_context():
        same = formulations.scale(f, items, Decimal("100000"), "ml")
    assert [l["required_in_stock_unit"] for l in same["lines"]] == \
        [l["required_in_stock_unit"] for l in result["lines"]]


# --- Preview = batch requirement = stock check = deduction ------------------------------------
@pytest.mark.parametrize("litres", QUANTITIES)
def test_scaling_is_consistent_from_preview_to_deduction(app, client, maker, litres):
    product, formulation, per_litre = per_litre_recipe(client)
    expected = {i: (q * litres).quantize(Decimal("0.001")) for i, q in per_litre.items()}

    # 1. Formulation page calculator.
    page = client.get(f"/manufacturer/formulations/{formulation['id']}?quantity={litres}&unit=L")
    text = page.get_data(as_text=True)
    assert page.status_code == 200 and "Per 1 L" in text and "100 g" in text
    assert f"Required for {litres} L" in text

    # 2. Planning preview.
    preview = client.get(f"/manufacturer/production/new?product_id={product['id']}"
                         f"&formulation_id={formulation['id']}&quantity={litres}&unit=L")
    assert preview.status_code == 200

    # 3. Stored batch requirements (in stock units), multiplied once.
    batch = new_batch(client, product, formulation, litres)
    stored = {r["raw_material_id"]: Decimal(str(r["planned_quantity"])) for r in batch["requirements"]}
    assert stored == expected

    detail = client.get(f"/manufacturer/production/{batch['id']}").get_data(as_text=True)
    assert "Per 1 L" in detail and f"Required for {litres} L" in detail

    # 4. Starting checks free stock against these figures; 5. completing deducts them.
    before = stock(app, per_litre)
    start(client, batch["id"])
    response = client.post(f"/api/production/batches/{batch['id']}/complete", json={
        "produced_quantity": litres,
        "consumption": [{"raw_material_id": i, "actual_quantity": str(q)} for i, q in stored.items()]})
    assert response.status_code == 200, response.get_json()
    after = stock(app, per_litre)
    assert {i: before[i] - after[i] for i in per_litre} == expected
    assert q1(app, "SELECT COUNT(*) AS n FROM inventory_transactions WHERE batch_id = %s "
                   "AND movement_type = 'PRODUCTION_CONSUMPTION'", (batch["id"],))["n"] == 4


def test_start_refuses_when_scaled_need_exceeds_stock(app, client, maker):
    product, formulation, _ = per_litre_recipe(client)
    # TiO2: 500 kg in stock, 0.1 kg per L -> 5,000 L would need exactly 500 kg; 5,001 L is short.
    ok = new_batch(client, product, formulation, 5000)
    short = new_batch(client, product, formulation, 5001)
    body = start(client, short["id"], expected=409)
    assert "Titanium Dioxide" in body["error"]["message"]
    start(client, ok["id"])


def test_hundred_litre_recipe_shows_per_litre_figures(app, client, maker):
    product, _, items = example_recipe(client)
    formulation = create_formulation(client, product["id"], items)  # written for 100 L
    text = client.get(f"/manufacturer/formulations/{formulation['id']}").get_data(as_text=True)
    # TiO2 15 kg / 100 L = 150 g per L; binder 20 L / 100 L = 200 ml per L; CaCO3 20,000 g = 200 g per L.
    assert "Per 1 L" in text
    for figure in ("150 g", "200 ml", "350 ml", "50 ml"):
        assert figure in text
    batch = new_batch(client, product, formulation, 10)
    stored = {r["raw_material_id"]: Decimal(str(r["planned_quantity"])) for r in batch["requirements"]}
    assert sorted(stored.values()) == sorted(
        [Decimal("2.000"), Decimal("3.500"), Decimal("1.500"), Decimal("2.000"), Decimal("0.500")])
